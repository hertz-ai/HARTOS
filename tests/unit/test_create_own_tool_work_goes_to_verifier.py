"""CREATE hands the action's own tool result to the StatusVerifier.

MEASURED live 2026-10-10 on the installed desktop (4B), agent 54 action 3,
"Call save_data_in_memory with the key teach.<that same user id> to save this
learner's updated progress ...", request a54-3c1e0febe271 (gui_app.log.1 and
gui_app.log): dispatched at 16:36:56, 16:38:23 and 16:39:54, given up at
16:41:12.  In those 4 minutes 16 seconds the model made 45 tool calls
(get_data_by_key 22, save_data_in_memory 7, get_user_id 5, read_book_page 4,
send_message_to_user 3, get_saved_metadata 3, list_books 1), answered in 42
tool messages.  Attempt 1 saved under keys it made up
(teach.user_11941619_11, teach.1234567890); the save the step asks for,
"Saved at teach.10202: {...}", came at 16:38:36 in attempt 2, and 28 tool
results followed it.  All 42 went back to the Assistant
(create_recipe.state_transition: "Message role is tool returning
assistant"), so the StatusVerifier, which speaks only after an Assistant turn
with no tool call, never spoke in any of the three attempts, and the build
ended on "[NEEDS-INPUT] action 3 not completing after 3 attempts", the
generic builder question, on a step whose work was done.

REUSE's selector already hands a tool result the Assistant ran to the
verifier (reuse_recipe.state_transition: ``return verify if last_speaker is
assistant else assistant``).  CREATE now does so for the result the
completion gate itself accepts as this action's receipt -- a real result of a
tool the action names, in its own dispatch window
(lifecycle_hooks.tool_result_is_action_work, which asks
_verifier_completion_has_conversation_evidence).  Any other tool result still
goes back to the Assistant: another tool's reply, a failed call, the
placeholder for a call that returned nothing, and every tool result of an
action that names no tool (that one is done by its written answer).

Driven through the REAL state_transition closure of create_agents (autogen's
constructors mocked, the seam tests/unit/test_create_gate_stops_the_chat.py
uses) and the REAL receipt gate, with the session's ledger and group chat
registered the way create_recipe registers them.
"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip('autogen', reason='autogen not installed')

from core.constants import HISTORICAL_TOOL_PLACEHOLDER, tool_reply_failed  # noqa: E402
from hartos import create_recipe as cr  # noqa: E402
from hartos.helper import Action  # noqa: E402
from hartos.lifecycle_hooks import (  # noqa: E402
    SEND_UNCONFIRMED_REPLY, USER_INPUT_EVIDENCE_KEY, clear_action_states,
    register_groupchat_for_session, register_ledger_for_session,
)

SAVE_ACTION = ("Call save_data_in_memory with the key teach.<that same user id> "
               "to save this learner's updated progress after the reply.")
PROSE_ACTION = "Write this turn's reply to the learner yourself, as your own chat message."
SERVED = ('save_data_in_memory', 'get_data_by_key', 'read_book_page',
          'send_message_to_user', 'get_user_id', 'send_message_to_roles')


def _dispatch(action_id, text):
    return {'role': 'user', 'name': 'ChatInstructor',
            'content': f'Execute Action {action_id}: {text} ,Latest User message: yes'}


def _call(call_id, fn, args):
    return {'role': 'assistant', 'name': 'Assistant', 'content': None,
            'tool_calls': [{'id': call_id, 'type': 'function',
                            'function': {'name': fn, 'arguments': json.dumps(args)}}]}


def _result(call_id, body):
    """The aggregate shape autogen's tool executor writes to the group log."""
    return {'role': 'tool', 'name': 'Assistant', 'content': body,
            'tool_responses': [{'tool_call_id': call_id, 'role': 'tool',
                                'content': body}]}


def _named(*args, **kwargs):
    agent = MagicMock()
    agent.name = kwargs.get('name', 'agent')
    return agent


class _Ledger:
    def __init__(self, text):
        self.tasks = {'action_1': SimpleNamespace(description=text, context={})}


@pytest.fixture
def build(test_user_id, test_prompt_id, mock_flask_app, sample_config_json):
    """The real CREATE selector for a one-action build, plus a way to put
    the session's ledger and group log in place for the receipt gate."""
    up = f'{test_user_id}_{test_prompt_id}'
    clear_action_states(up)
    cr._STATE_TRANSITION_LOOP_STATE.pop(up, None)
    cr._ASSISTANT_STREAK_STATE.pop(up, None)
    patches = [patch('hartos.create_recipe.config_list',
                     [{'model': 'test', 'api_key': 'test'}])]
    mocks = {}
    for name in ('AssistantAgent', 'UserProxyAgent', 'GroupChat', 'GroupChatManager'):
        p = patch(f'hartos.create_recipe.autogen.{name}', side_effect=_named)
        patches.append(p)
        mocks[name] = p.start()
    patches[0].start()

    def make(action_text, messages):
        task = Action([action_text])
        tasks = patch.object(cr, 'user_tasks', {up: task})
        tasks.start()
        patches.append(tasks)
        out = cr.create_agents(test_user_id, task, test_prompt_id)
        select = mocks['GroupChat'].call_args.kwargs['speaker_selection_method']
        agents = out[6]
        serving = SimpleNamespace(
            name='Helper', _function_map={t: (lambda: None) for t in SERVED},
            llm_config={'tools': []})
        group = SimpleNamespace(messages=messages, agents=[serving])
        # What create_agents registers is autogen's own GroupChat; the gate
        # reads the registered one, so the log under test is registered.
        register_groupchat_for_session(up, group)
        ledger = _Ledger(action_text)
        register_ledger_for_session(up, ledger)
        return SimpleNamespace(select=lambda: select(agents['assistant'], group),
                               ledger=ledger,
                               assistant=agents['assistant'],
                               verify=agents['verify'])

    try:
        yield make
    finally:
        for p in reversed(patches):
            p.stop()
        register_groupchat_for_session(up, SimpleNamespace(messages=[], agents=[]))
        register_ledger_for_session(up, None)
        clear_action_states(up)
        cr._STATE_TRANSITION_LOOP_STATE.pop(up, None)
        cr._ASSISTANT_STREAK_STATE.pop(up, None)


SAVED = 'Saved at teach.10202: {"book": "The Water Cycle", "pages_taught": [1]}'


class TestTheActionsOwnWorkGoesToTheVerifier:

    def test_the_named_tools_real_result_is_judged_now(self, build):
        """The live shape of agent 54 action 3: the save succeeded."""
        s = build(SAVE_ACTION, [
            _dispatch(1, SAVE_ACTION),
            _call('c1', 'save_data_in_memory', {'key': 'teach.10202'}),
            _result('c1', SAVED)])
        assert s.select() is s.verify, (
            "the action's own save returned its work and went back to the "
            "Assistant, so the verifier never judged it: live 2026-10-10, 28 "
            "further tool results and [NEEDS-INPUT] after 3 attempts")

    def test_one_own_result_in_an_aggregate_is_enough(self, build):
        """Live 16:37:39 in that run (attempt 1): a send and a save answered
        in one tool message."""
        s = build(SAVE_ACTION, [
            _dispatch(1, SAVE_ACTION),
            {'role': 'assistant', 'name': 'Assistant', 'content': None,
             'tool_calls': [
                 {'id': 's1', 'type': 'function', 'function': {
                     'name': 'send_message_to_user', 'arguments': '{}'}},
                 {'id': 's2', 'type': 'function', 'function': {
                     'name': 'save_data_in_memory', 'arguments': '{}'}}]},
            {'role': 'tool', 'name': 'Assistant', 'content': 'Message sent',
             'tool_responses': [
                 {'tool_call_id': 's1', 'role': 'tool', 'content': 'Message sent'},
                 {'tool_call_id': 's2', 'role': 'tool', 'content': SAVED}]}])
        assert s.select() is s.verify


READ_ACTION = ("Call get_user_id, then get_data_by_key with the key teach.<that "
               "user id> to read this learner's saved progress.")


class TestAnActionNamingTwoToolsWaitsForBoth:
    """Agent 54's action 1, verbatim in shape: the user id alone is not the
    progress the action reads."""

    def test_the_first_tools_result_goes_back_to_the_assistant(self, build):
        s = build(READ_ACTION, [
            _dispatch(1, READ_ACTION),
            _call('u1', 'get_user_id', {}),
            _result('u1', '10202')])
        assert s.select() is s.assistant, (
            'get_user_id alone handed the turn to the verifier; a "completed" '
            'there skips reading the saved progress')

    def test_the_second_tools_result_is_judged(self, build):
        s = build(READ_ACTION, [
            _dispatch(1, READ_ACTION),
            _call('u1', 'get_user_id', {}),
            _result('u1', '10202'),
            _call('k1', 'get_data_by_key', {'key': 'teach.10202'}),
            _result('k1', '[KV] teach.10202 = {"book": "The Water Cycle"}')])
        assert s.select() is s.verify

    def test_a_failed_second_call_does_not_count(self, build):
        s = build(READ_ACTION, [
            _dispatch(1, READ_ACTION),
            _call('u1', 'get_user_id', {}),
            _result('u1', '10202'),
            _call('k1', 'get_data_by_key', {'key': 'teach.10202'}),
            _result('k1', 'Error: the memory store is not readable'),
            _call('u2', 'get_user_id', {}),
            _result('u2', '10202')])
        assert s.select() is s.assistant


class TestEverythingElseStillGoesBackToTheAssistant:

    def test_another_tools_result(self, build):
        s = build(SAVE_ACTION, [
            _dispatch(1, SAVE_ACTION),
            _call('c1', 'read_book_page', {'page_number': 4}),
            _result('c1', '{"book": "The Water Cycle", "page_number": 1}')])
        assert s.select() is s.assistant

    def test_a_failed_call_of_the_named_tool(self, build):
        failed = 'Error: the memory store is not writable'
        assert tool_reply_failed(failed), 'precondition: the one failure rule'
        s = build(SAVE_ACTION, [
            _dispatch(1, SAVE_ACTION),
            _call('c1', 'save_data_in_memory', {'key': 'teach.10202'}),
            _result('c1', failed)])
        assert s.select() is s.assistant

    def test_the_placeholder_for_a_call_that_returned_nothing(self, build):
        s = build(SAVE_ACTION, [
            _dispatch(1, SAVE_ACTION),
            _call('c1', 'save_data_in_memory', {'key': 'teach.10202'}),
            _result('c1', HISTORICAL_TOOL_PLACEHOLDER)])
        assert s.select() is s.assistant

    def test_a_tool_result_of_an_action_that_names_no_tool(self, build):
        """A prose action is done by its written answer, not a tool reply.
        read_book_page is not bookkeeping, so the gate's receipt rule alone
        would accept its reply for an action naming no tool: only the
        names-no-tool rule keeps this result with the Assistant."""
        s = build(PROSE_ACTION, [
            _dispatch(1, PROSE_ACTION),
            _call('c1', 'read_book_page', {'page_number': 1}),
            _result('c1', '{"book": "The Water Cycle", "page_number": 1}')])
        assert s.select() is s.assistant

    def test_a_result_outside_the_actions_dispatch_window(self, build):
        """No dispatch of this action before it: not this action's receipt."""
        s = build(SAVE_ACTION, [
            _call('c1', 'save_data_in_memory', {'key': 'teach.10202'}),
            _result('c1', SAVED)])
        assert s.select() is s.assistant


RESPOND = "Respond to user"
SENT = ('Message sent successfully to user with request_id: '
        'msg_1795836371079_28klty-intermediate')
GREETING = {'text': "Hey there! I'm Nia, and I'm genuinely excited to work "
                    "with you on this. What would you like to do today?"}
# A send that declares it expects no reply delivers; an undeclared one is a
# question (lifecycle_hooks.send_is_ask, the fail-safe).
TOLD = {'text': "I can make pictures and videos from your words, search the "
                "web, and read books with you.", 'expects_reply': False}


class TestTheSendThatDeliversANoToolStepIsJudged:
    """Live 2026-11-28 08:56 IST, agent 13 ("Nia"), turn
    msg_1795836371079_28klty, a one-step plan "Respond to user": the
    Assistant sent its greeting, the send came back to the Assistant, it wrote
    "@user I've sent a warm welcome message ...", '@User' ended the round with
    the step still open, and the pending loop posted "Execute Action 1" again.
    The person got the greeting three times in 14 s; the verifier spoke only
    after the third.  The step is judged when the Assistant turns to the
    person about a send that already came back: the send that delivers a
    no-tool step's output (lifecycle_hooks.user_output_receipt) or the
    question it put to its person (step_open_question), which the verifier
    then holds for its answer.  The send's own result still goes back to the
    Assistant, so a step that says "Let me check that" and then searches
    keeps its search (review of e15546f92)."""

    NARRATED = {'role': 'user', 'name': 'Assistant',
                'content': "@user I've sent a warm welcome message to greet you."}

    def test_the_narrated_greeting_goes_to_the_verifier(self, build):
        """The live send ended "What would you like to do today?"."""
        s = build(RESPOND, [
            _dispatch(1, RESPOND),
            _call('g1', 'get_user_id', {}),
            _result('g1', '10202'),
            _call('s1', 'send_message_to_user', GREETING),
            _result('s1', SENT),
            self.NARRATED])
        assert s.select() is s.verify, (
            'the Assistant narrated its greeting as @user, the round ended '
            'with the step open and the step was posted again: the person '
            'got the same greeting three times')

    def test_the_narrated_send_of_the_output_goes_to_the_verifier(self, build):
        s = build(RESPOND, [
            _dispatch(1, RESPOND),
            _call('s1', 'send_message_to_user', TOLD),
            _result('s1', SENT),
            self.NARRATED])
        assert s.select() is s.verify

    def test_the_sends_own_result_goes_back_to_the_assistant(self, build):
        """Review of e15546f92: judged at the result, an interim "Let me
        check that" held the step before its search or page read ran."""
        s = build(RESPOND, [
            _dispatch(1, RESPOND),
            _call('s1', 'send_message_to_user', {'text': 'Let me check that for you.'}),
            _result('s1', SENT)])
        assert s.select() is s.assistant

    def test_work_after_an_interim_send_goes_back_to_the_assistant(self, build):
        s = build(RESPOND, [
            _dispatch(1, RESPOND),
            _call('s1', 'send_message_to_user', {'text': 'Let me check that for you.'}),
            _result('s1', SENT),
            _call('q1', 'google_search', {'query': 'water cycle'}),
            _result('q1', 'The water cycle is evaporation, condensation, rain.')])
        assert s.select() is s.assistant

    def test_an_at_user_with_no_send_made_ends_the_round_as_before(self, build):
        s = build(RESPOND, [
            _dispatch(1, RESPOND),
            {'role': 'user', 'name': 'Assistant',
             'content': '@user What would you like to do today?'}])
        assert s.select() is not s.verify

    def test_the_verifiers_own_at_user_is_not_sent_back_to_the_verifier(self, build):
        """Review of 2ae5e5d7a: any message with '@user' asked the check, so
        the verifier's own "@user ..." came back to it round after round."""
        s = build(RESPOND, [
            _dispatch(1, RESPOND),
            _call('s1', 'send_message_to_user', TOLD),
            _result('s1', SENT),
            {'role': 'user', 'name': 'StatusVerifier',
             'content': '@user the step is waiting for your answer.'}])
        assert s.select() is not s.verify

    def test_a_failed_send_goes_back_to_the_assistant(self, build):
        s = build(RESPOND, [
            _dispatch(1, RESPOND),
            _call('s1', 'send_message_to_user', TOLD),
            _result('s1', 'Error: the message could not be delivered')])
        assert s.select() is s.assistant

    def test_a_telling_send_does_not_finish_a_step_that_names_a_tool(self, build):
        """The save step's receipt is the save; a send that only tells the
        person something is not (the gate's _receipt_is_real_work)."""
        s = build(SAVE_ACTION, [
            _dispatch(1, SAVE_ACTION),
            _call('s1', 'send_message_to_user', TOLD),
            _result('s1', SENT)])
        assert s.select() is s.assistant

    def test_an_undeclared_send_in_a_tool_step_is_an_open_question(self, build):
        """A send that declares nothing counts as a question (send_is_ask,
        the fail-safe), and an open question goes to the verifier whatever
        tools the step names (#257).  The send tool cannot deliver this
        shape: expects_reply is a required argument, and a call without it
        fails and sends nothing.  It is kept to pin that the selector asks
        the one rule (step_open_question) and has no second "did it ask"
        rule of its own.  Until #257 this test expected the Assistant."""
        s = build(SAVE_ACTION, [
            _dispatch(1, SAVE_ACTION),
            _call('s1', 'send_message_to_user', GREETING),
            _result('s1', SENT)])
        assert s.select() is s.verify

    def test_a_send_before_the_steps_dispatch_is_not_its_receipt(self, build):
        s = build(RESPOND, [
            _call('s1', 'send_message_to_user', TOLD),
            _result('s1', SENT)])
        assert s.select() is s.assistant


# Live 2026-11-30 06:24 IST, agent 361 "Tamil Speech Practice" on the owner's
# tablet, action 1 verbatim (its plan's spelling of veedu kept).
WORD_ACTION = ("send_message_to_user: Display one simple Tamil word (e.g., 'thanni' "
               "for water, 'paal' for milk, 'pazham' for fruit, 'vedeu' for house) "
               "in English letters along with its meaning, and ask the child to say it.")
ASKED_WORD = {'text': 'Word: Paal (milk). Can you try to say "Paal" out loud?',
              'expects_reply': True}
TOLD_WORD = {'text': 'Paal means milk in Tamil.', 'expects_reply': False}
BOTH_ACTION = ("Call get_user_id, then send_message_to_user to ask the child "
               "to say the word.")
# Agent 95530004763's flow 0 action 5, verbatim (data/prompts).
ROLES_ACTION = "send_message_to_roles: parent_agent: request name details if missing"
ASKED_NAME = {'text': 'What name shall I call you?', 'expects_reply': True}
# ask_person's reply when its person is in the chat
# (integrations.agent_engine.person_ask, 'ask_in_the_chat').
CARD_REFUSED = json.dumps({
    'answered': False, 'refused': 'ask_in_the_chat', 'status': 'refused',
    'note': 'Ask in the chat with send_message_to_user, expects_reply true.'})


class TestAStepWhoseToolIsTheSendWaitsForItsAnswer:
    """Live 2026-11-30 06:24:14-06:25:19 IST, agent 361 action 1, request
    2e4fca2b: the send asked the child to say "Paal" (expects_reply true) and
    came back to the Assistant ("Message role is tool returning assistant"),
    which wrote "Great job! You're doing wonderfully!" for an attempt nobody
    made and sent Pazham, Vedu, Thanni, Kaalai and more: ten sends in 49 s
    (06:24:18-06:25:07).  Only attempt 2's verifier held the step for the
    child ([OPEN-QUESTION]).

    The step's one named tool is the send, so its question is its own work
    coming back, not the interim "Let me check that" of a step whose work is
    another tool (review of e15546f92): the verifier gets it at once and holds
    the step for the answer, as it does for a no-tool step's question.

    #257, 2026-12-10: a step that names another tool and asked its person
    goes to the verifier too (the last tests of this class).  Its send that
    only tells still goes back to the Assistant."""

    def test_its_question_goes_to_the_verifier(self, build):
        s = build(WORD_ACTION, [
            _dispatch(1, WORD_ACTION),
            _call('s1', 'send_message_to_user', ASKED_WORD),
            _result('s1', SENT)])
        assert s.select() is s.verify, (
            'the step asked the child to say the word and the turn went back '
            'to the Assistant, which praised an attempt never made and sent '
            'the next word: live, ten sends in 49 s')

    def test_a_bookkeeping_call_after_its_question_still_waits(self, build):
        """Live: after the question the model saved the word, then sent the
        next one."""
        s = build(WORD_ACTION, [
            _dispatch(1, WORD_ACTION),
            _call('s1', 'send_message_to_user', ASKED_WORD),
            _result('s1', SENT),
            _call('m1', 'save_data_in_memory', {'key': 'tamil_word_1'}),
            _result('m1', 'Saved at tamil_word_1: {"word": "Paal"}')])
        assert s.select() is s.verify

    def test_its_narrated_question_goes_to_the_verifier(self, build):
        s = build(WORD_ACTION, [
            _dispatch(1, WORD_ACTION),
            _call('s1', 'send_message_to_user', ASKED_WORD),
            _result('s1', SENT),
            TestTheSendThatDeliversANoToolStepIsJudged.NARRATED])
        assert s.select() is s.verify

    def test_its_delivered_send_is_judged_as_before(self, build):
        s = build(WORD_ACTION, [
            _dispatch(1, WORD_ACTION),
            _call('s1', 'send_message_to_user', TOLD_WORD),
            _result('s1', SENT)])
        assert s.select() is s.verify

    @pytest.mark.parametrize('after', [
        [_call('q1', 'google_search', {'query': 'tamil words for kids'}),
         _result('q1', 'Paal (milk), Thanni (water), Pazham (fruit).')],
        [TestTheSendThatDeliversANoToolStepIsJudged.NARRATED],
    ], ids=['a later tool result', 'a narrated @user'])
    def test_what_follows_its_delivered_send_is_judged(self, build, after):
        """rv_2619 N1 on 2619e1406, which did not name it: once the step's
        send has put its output in front of the person, whatever comes back
        next goes to the verifier, because the delivered send is found
        anywhere in the step's window (lifecycle_hooks.user_output_receipt),
        not only in the result that just came back.  Before 2619e1406 a
        later tool result here went back to the Assistant.  One verifier call
        per such result; the verdict decides whether the step is done."""
        s = build(WORD_ACTION, [
            _dispatch(1, WORD_ACTION),
            _call('s1', 'send_message_to_user', TOLD_WORD),
            _result('s1', SENT)] + after)
        assert s.select() is s.verify

    def test_a_failed_send_goes_back_to_the_assistant(self, build):
        s = build(WORD_ACTION, [
            _dispatch(1, WORD_ACTION),
            _call('s1', 'send_message_to_user', ASKED_WORD),
            _result('s1', 'Error: the message could not be delivered')])
        assert s.select() is s.assistant

    def test_a_question_before_its_dispatch_is_not_its_question(self, build):
        s = build(WORD_ACTION, [
            _call('s1', 'send_message_to_user', ASKED_WORD),
            _result('s1', SENT)])
        assert s.select() is s.assistant

    # A step that names another tool beside the send (#257).  Live
    # 2026-12-10 15:19-15:25 IST, agent 95530004763, flow 0 action 5: the
    # step names send_message_to_roles, ask_person was refused with the note
    # to ask in the chat, and the step asked with send_message_to_user
    # (expects_reply true).  Each asking send came back to the Assistant,
    # which asked again 9 s later, and on a later turn asked twice and then
    # praised an attempt nobody made, all in 14 s.  The verifier held the
    # step only when its verdict came ([OPEN-QUESTION]).

    def test_a_refused_card_then_a_question_in_the_chat_goes_to_the_verifier(
            self, build):
        """The live shape: the step names another tool, and its question
        went out through the send after ask_person was refused."""
        s = build(ROLES_ACTION, [
            _dispatch(1, ROLES_ACTION),
            _call('p1', 'ask_person', {'question': ASKED_NAME['text']}),
            _result('p1', CARD_REFUSED),
            _call('s1', 'send_message_to_user', ASKED_NAME),
            _result('s1', SENT)])
        assert s.select() is s.verify, (
            'the step asked its person and the turn went back to the '
            'Assistant, which asked again and then praised an attempt '
            'nobody made: live 2026-12-10, agent 95530004763 action 5')

    def test_a_step_that_also_names_another_tool_waits_for_its_answer(self, build):
        """Until #257 this step went back to the Assistant
        (test_a_step_that_also_names_another_tool_goes_on_to_it)."""
        s = build(BOTH_ACTION, [
            _dispatch(1, BOTH_ACTION),
            _call('s1', 'send_message_to_user', ASKED_WORD),
            _result('s1', SENT)])
        assert s.select() is s.verify

    @pytest.mark.parametrize('tool, args, body', [
        ('get_data_by_key', {'key': 'profile'}, '[KV] profile = {"name": "Mira"}'),
        ('save_data_in_memory', {'key': 'practice_session_complete'},
         'Saved at practice_session_complete: {"result": "success"}'),
    ])
    def test_bookkeeping_after_its_question_still_waits(self, build, tool,
                                                        args, body):
        """Live: with the question out the model read and saved memory, the
        save holding a result for a drill nobody answered."""
        s = build(ROLES_ACTION, [
            _dispatch(1, ROLES_ACTION),
            _call('s1', 'send_message_to_user', ASKED_NAME),
            _result('s1', SENT),
            _call('m1', tool, args),
            _result('m1', body)])
        assert s.select() is s.verify

    @pytest.mark.parametrize('body', [
        'Error: the message could not be delivered', SEND_UNCONFIRMED_REPLY])
    def test_its_question_that_did_not_reach_the_person_is_no_question(
            self, build, body):
        s = build(BOTH_ACTION, [
            _dispatch(1, BOTH_ACTION),
            _call('s1', 'send_message_to_user', ASKED_WORD),
            _result('s1', body)])
        assert s.select() is s.assistant

    def test_its_telling_send_goes_on_to_its_other_tool(self, build):
        """A send that only tells is not the work of a step that names
        another tool: no open question, and no output receipt either."""
        s = build(BOTH_ACTION, [
            _dispatch(1, BOTH_ACTION),
            _call('s1', 'send_message_to_user', TOLD_WORD),
            _result('s1', SENT)])
        assert s.select() is s.assistant

    def test_its_question_before_its_dispatch_is_not_its_question(self, build):
        s = build(BOTH_ACTION, [
            _call('s1', 'send_message_to_user', ASKED_WORD),
            _result('s1', SENT)])
        assert s.select() is s.assistant

    def test_once_answered_it_goes_on_to_its_other_tool(self, build):
        """The person's answer, recorded from a later request, closes the
        question: the next tool result goes back to the Assistant, which
        goes on to the tool the step names."""
        s = build(BOTH_ACTION, [
            _dispatch(1, BOTH_ACTION),
            _call('s1', 'send_message_to_user', ASKED_WORD),
            _result('s1', SENT),
            {'role': 'user', 'name': 'UserProxy', 'content': 'Paal'},
            _call('k1', 'get_data_by_key', {'key': 'profile'}),
            _result('k1', '[KV] profile = {"name": "Mira"}')])
        s.ledger.tasks['action_1'].context[USER_INPUT_EVIDENCE_KEY] = [{
            'action_id': 1, 'flow': 0, 'answer': 'Paal',
            'request_id': 'msg_the_persons_next_turn'}]
        assert s.select() is s.assistant


# ── what the verifier path does with a step whose other tool has not run ──
#
# The reviewer of #257 could not run this: once the selector hands such a
# step to the verifier at its question's result, does the hold that exists
# (lifecycle_hooks._verdict_the_question_holds, 6433d8b37) keep it open, and
# does it complete only after its tool ran once the person answered?  Asked
# of the real functions through the seam of
# tests/unit/test_a_create_step_that_asked_waits_for_its_answer.py, whose
# own cases have the search already run when the step is held.

from tests.unit.test_a_create_step_that_asked_waits_for_its_answer import (  # noqa: E402,F401
    ANSWERED_IN, ASKED_IN, CHOICE, MIXED_STEP, _mixed_owner, _mixed_verdict,
    _mixed_window, selector, turn)


def test_a_question_asked_before_the_steps_tool_ran_is_held_by_the_verdict(
        selector, turn):
    """The search has not run, the question is out: whatever the verifier
    says the verdict is pending, and on the person's turn the round ends
    with the step held for the answer."""
    s = selector
    s.ledger.tasks['action_1'].description = MIXED_STEP
    s.group.messages[:] = _mixed_window(searched=False)
    asking_send = len(s.group.messages) - 1
    turn(ASKED_IN)
    for status in ('completed', 'pending'):
        verdict = dict(_mixed_verdict(cited=asking_send), status=status)
        settled = s.lh.verdict_the_tool_settles(s.up, 1, dict(verdict))
        assert settled.get('status') == 'pending', (status, settled)
    s.group.messages.append({'role': 'user', 'name': 'StatusVerifier',
                             'content': json.dumps(verdict)})
    assert s.select(s.verify, s.group) is None, 'the round did not end'
    assert s.task._needs_user_input_action_id == 1, 'the step was not held'
    assert s.lh.step_open_question(s.up, 1) is not None


def test_the_completion_owner_keeps_that_step_open(selector, turn, tmp_path,
                                                   monkeypatch):
    turn(ASKED_IN)
    window = _mixed_window(searched=False)
    state, result, still_open, _reply = _mixed_owner(
        selector, tmp_path, monkeypatch, window, cited=len(window) - 1)
    assert state == selector.lh.ActionState.PENDING, (state, result)
    assert still_open is not None and still_open[1] == CHOICE, still_open


def test_after_the_answer_that_step_completes_once_its_tool_has_run(
        selector, turn, tmp_path, monkeypatch):
    """The other half is pinned beside the seam: with the answer in and no
    search, the step is not completed (test_once_answered_a_step_naming_
    another_tool_still_needs_that_tools_receipt, searched False)."""
    turn(ANSWERED_IN)
    window = _mixed_window(searched=False, answered=True) + [
        _call('gs2', 'google_search', {'query': 'bubble words game'}),
        _result('gs2', 'Bubble words: blow a bubble, say the word, pop it.')]
    state, result, still_open, _reply = _mixed_owner(
        selector, tmp_path, monkeypatch, window, cited=len(window) - 1,
        answered_in=ANSWERED_IN)
    assert still_open is None, still_open
    assert state == selector.lh.ActionState.COMPLETED, (state, result)
