"""A person's own REUSE turn ends when its question to them has gone out.

Owner, 16 Dec 2026: "the turn stops without any additional rounds when a
response is sent rather than saying future responses are computed and not
allowed to reach the person, unless there is a genuine reason to loop and ask
question repeatedly within seconds in same groupchat turn".

WHAT RAN BEFORE (review rv_turn_end, 4 of 5 measured turns): the Assistant
holds send_message_to_user itself, so the send's receipt is the Assistant's
own message, and the selector's last line sent it to the StatusVerifier.
That one model call (1.8 to 32.9 s on the 4B) answered "completed", which was
the only thing that took the turn into the fabrication gate, where the step
was held for the person.  Its words reached nobody.  It is NOT an Assistant
closing line: no such line exists.

NOW: the selector's own "question out, ending the round" rule also applies
at that hop.  The tail is a tool result, the turn is a person's own, and the
step's window holds a delivered send that itself declared a question
(_reuse_runs_alone; a 'pending' verdict makes no message a question here,
rv_9c04 findings A and B): the round ends with no further model call.  The
turn's exit then records the ask under the turn's own request id and takes
the wait, for a step that names another tool too (the fabrication gate's
hold, folded into _reuse_note_ask_and_wait).  On the turn that carries the
person's reply to the step's earlier question this holds for a step whose
words name no tool but the send (the reply is recorded, then the new
question held, rv_9c04 finding C); a step naming another tool keeps its
verdict there.

Scope: the asking send on a person's own REUSE turn.  A plain answer
(expects_reply false), CREATE, the timer, visual and persona groups and the
default assistant are unchanged, and the cases below pin that.

The turn tests drive the REAL group rr.create_agents_for_user builds, its
real selector, real autogen and the real wire hook through rr.chat_agent;
the model server is the Wire of
test_a_steered_helper_is_made_to_call_the_tool_it_owes.py (a fake HTTP
transport that keeps every request body), so model calls are counted and no
test can reach a model.  The route tests ask the same real selector who
speaks after one receipt.

    python -m pytest tests/unit/test_a_turn_ends_when_its_question_is_out.py -q
"""
from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

pytest.importorskip('autogen', reason='autogen not installed')
pytest.importorskip('httpx')

from core import agent_tools  # noqa: E402
from hartos import helper as hh  # noqa: E402
from hartos.lifecycle_hooks import (  # noqa: E402
    SEND_DELIVERED_PREFIX, SEND_UNCONFIRMED_REPLY, ledger_open_ask,
    person_waits_on, recorded_answers)
from tests.unit.loading_engine import turn  # noqa: E402
from tests.unit.test_create_loop_end_to_end import (  # noqa: E402,F401  (fixture)
    PROMPT_ID, USER_ID, create_env)
from tests.unit.test_a_steered_helper_is_made_to_call_the_tool_it_owes import (  # noqa: E402,F401
    PARENT_LONE_SEND_STEER, RID, SEND, _client_code, every_list, h, in_order,
    last_text, results_of, steer_texts)
from tests.unit.test_the_agent_may_stay_silent_on_speech_not_for_it import (  # noqa: E402,F401
    HEARD, _a_clean_thread, real)

RID_REPLY = 'rq-turnend-reply-2'
DAEMON_RID = 'daemon_goal-turnend-1'
VERIFIER = 'StatusVerifier'
READ, SAVE, SILENT = 'get_data_by_key', 'save_data_in_memory', 'stay_silent'

#: A step whose words name no tool but the send (reuse_recipe._reuse_ask_only_step).
ASK_STEP = ('send_message_to_user: ask the person which city they want the '
            'weather for and wait for their answer')
#: Cafe Flow's shape (24 Nov): a read banked in the recipe, and the step asks.
READ_STEP = ("get_data_by_key: key 'home_city'; if it is missing, ask the "
             "person which city they live in")
BANKED_READ = [{'steps': 'get_data_by_key({"key": "home_city"})', 'tool_name': READ}]
#: The drill's shape: ask, wait, then save what the person said.
DRILL_STEP = ("send_message_to_user: ask the person to say 'ba' and wait for "
              "them to try, then save_data_in_memory what they said under the "
              "key attempt")

#: A step that only saves: nothing in it asks or sends (the live turn of
#: 16 Dec 01:33 IST that rv_9c04 replayed for its finding A).
SAVE_STEP = "save_data_in_memory: save the person's home city under the key home_city"
#: A line that asks nothing (expects_reply false).
PROGRESS = 'One moment, I am looking that up for you.'
HOME_SAVE_CALL = (SAVE, {'key': 'home_city', 'value': 'Chennai'})

Q_CITY = 'Which city would you like the weather for?'
Q_HOME = 'Which city do you live in?'
Q_BA = "Can you say 'ba' for me?"
Q_AGAIN = 'And which part of that city are you in?'
STATEMENT = 'Today in Chennai it is 31 degrees and humid.'
#: Words no turn may reach: the Assistant is asked again only if a model
#: call ran after the question went out.
AGAIN = 'CALLED-AGAIN-AFTER-THE-QUESTION-WENT-OUT'
LATE_WORDS = 'and please give it in Celsius'

READ_CALL = (READ, {'key': 'home_city'})
SAVE_CALL = (SAVE, {'key': 'attempt', 'value': 'ba'})


def _ask(text):
    return (SEND, {'text': text, 'expects_reply': True})


def _plain(text):
    return (SEND, {'text': text, 'expects_reply': False})


def _message(*calls):
    return {'content': None, 'calls': list(calls)}


def _then_wrong(*calls):
    """The Assistant's one message of calls; any later call says AGAIN."""
    return in_order(_message(*calls), {'content': AGAIN})


@pytest.fixture
def chat(real):
    """The real REUSE turn on the real group, for one step under test (it is
    action 1 of two, so never its flow's last step)."""
    h_, rr = real.h, real.rr

    def build(step, banked=None):
        s = real.build(step)
        if banked is not None:
            rr._reuse_action_at(s.up, 1)['recipe'] = banked
            assert rr._reuse_action_declares_tool(s.up, 1), (
                'precondition: the step did not read as banking a tool')
        return s

    def say(s, words, request_id=RID, open_mic=False):
        told = len(h_.person)
        r = real.say(s, words, open_mic=open_mic, request_id=request_id)
        r.seats = [x.seat for x in r.sent]
        r.told = [p.get('message') for p in h_.person[told:]]
        return r

    def flow(s):
        return rr._reuse_action_flow(s.up, 1)

    def route(s, receipt, request_id=RID, expects_reply=True):
        """Who the real selector picks after the Assistant's own send
        receipt ``receipt`` in step 1's window."""
        rr.user_tasks[s.up].current_action = 1
        rr.request_id_list[s.up] = request_id
        with h_.env.app.app_context(), turn(request_id):
            s.group.messages[:] = [
                {'role': 'user', 'name': 'ChatInstructor',
                 'content': rr._build_reuse_action_message(s.up, 1)},
                {'role': 'assistant', 'name': 'Assistant', 'content': None,
                 'tool_calls': [{'id': 'call_route_1', 'type': 'function', 'function': {
                     'name': SEND, 'arguments': json.dumps(
                         {'text': Q_CITY, 'expects_reply': expects_reply})}}]},
                {'role': 'tool', 'name': 'Assistant', 'content': receipt,
                 'tool_responses': [{'tool_call_id': 'call_route_1', 'role': 'tool',
                                     'content': receipt}]}]
            return s.group.speaker_selection_method(s.assistant, s.group)

    def verifier(s):
        return next(a for a in s.group.agents if a.name == VERIFIER)

    return SimpleNamespace(h=h_, rr=rr, build=build, say=say, flow=flow,
                           route=route, verifier=verifier, wire=h_.wire)


def _delivered(request_id=RID):
    """The send tool's own success reply (reuse_recipe.send_message_to_user1)."""
    return f'{SEND_DELIVERED_PREFIX} with request_id: {request_id}'


def _ended_at_its_question(chat, s, r, question, request_id=RID):
    """The four things a person's turn that asked must show: no model call
    after the send, the question as the reply, the step waiting, and the ask
    recorded under this turn's own request id."""
    assert r.told == [question], f'precondition: the question went out once: {r.told}'
    assert r.seats == ['Assistant'], (
        f'a model was asked again after the question went out: {r.seats}')
    assert AGAIN not in json.dumps([x.body for x in r.sent])
    assert r.reply == question, repr(r.reply)
    assert chat.rr.user_tasks[s.up].current_action == 1, 'the step moved'
    assert person_waits_on(s.up, 1, chat.flow(s)), 'the step does not wait for the person'
    ask = ledger_open_ask(s.up, 1, chat.flow(s)) or {}
    assert ask.get('request_id') == request_id and ask.get('via') == 'send', ask
    assert str(ask.get('question') or '').startswith(question[:40]), ask


# ── 1. an ask-only step ──────────────────────────────────────────────────────

def test_1_an_ask_step_ends_its_turn_at_the_question(chat):
    """RED before: the send's receipt went to the StatusVerifier, one more
    model call whose words reached nobody."""
    s = chat.build(ASK_STEP)
    chat.wire.answers['Assistant'] = _then_wrong(_ask(Q_CITY))
    r = chat.say(s, 'hello')
    _ended_at_its_question(chat, s, r, Q_CITY)


def test_1_the_selector_ends_the_round_at_a_delivered_asking_send(chat):
    """The same hop, asked of the real selector alone.  RED before: it
    answered the StatusVerifier."""
    s = chat.build(ASK_STEP)
    assert chat.route(s, _delivered()) is None


# ── 2. a tool step that asked (rv_turn_end F1) ───────────────────────────────

@pytest.mark.parametrize('step, banked, calls, question, owed', [
    (READ_STEP, BANKED_READ, (READ_CALL, _ask(Q_HOME)), Q_HOME, READ),
    (DRILL_STEP, None, (_ask(Q_BA), SAVE_CALL), Q_BA, SAVE),
], ids=['a banked read, then the question', 'the question, then a named save'])
def test_2_a_tool_step_that_asked_ends_its_turn_and_is_held(
        chat, step, banked, calls, question, owed):
    """The 24 Nov Cafe Flow defect, kept fixed: the round now ends without a
    verdict, so the fabrication gate (the only place that held a step naming
    another tool) is never reached.  The turn's exit holds it instead.
    Without that the step is not held, the next turn's words are not read as
    the reply, and the step asks again.

    RED before: one StatusVerifier call after the send."""
    rr = chat.rr
    s = chat.build(step, banked)
    assert not rr._reuse_names_only_the_ask_tool(
        rr._reuse_step_referenced_tools(s.up, 1, s.group)), (
        'precondition: the step names a tool besides the send')
    chat.wire.answers['Assistant'] = _then_wrong(*calls)
    r = chat.say(s, 'hello')
    assert results_of(every_list(s), owed), f'precondition: {owed} ran beside the question'
    _ended_at_its_question(chat, s, r, question)

    # The next turn: the person's words are the reply to that question, and
    # the tool that ran beside the question is owed again after it.
    chat.wire.answers['Assistant'] = in_order({'content': 'Thank you, I have noted that.'})
    r2 = chat.say(s, 'Chennai', request_id=RID_REPLY)
    assert rr._REUSE_REPLY_PREFACE in last_text(r2.sent[0].body), (
        "the next turn's words were not taken as the reply to the open question")
    assert question not in r2.told, 'the person was asked the same question again'
    steers = steer_texts(r2.messages)
    assert steers and owed in steers[0], (
        f'{owed} ran before the person answered and was not owed again: {steers[:1]}')


# ── 3. the question and another call in one message ──────────────────────────

def test_3_another_call_in_the_same_message_still_runs(chat):
    """Nothing is cut between a call and its execution: both calls of the
    one message run, then the round ends.  RED before: one more model call."""
    s = chat.build(ASK_STEP)
    chat.wire.answers['Assistant'] = _then_wrong(_ask(Q_CITY), READ_CALL)
    r = chat.say(s, 'hello')
    assert len(results_of(every_list(s), READ)) >= 1, 'the call beside the send never ran'
    assert r.told == [Q_CITY]
    assert r.seats == ['Assistant'], r.seats
    assert person_waits_on(s.up, 1, chat.flow(s))


# ── 4. a send that did not reach the person ──────────────────────────────────

@pytest.mark.parametrize('receipt', [
    f'Failed to send message to user with request_id: {RID}',
    f'{SEND_UNCONFIRMED_REPLY}: a send of these same words in this request '
    f'is not confirmed yet',
    'Error: Function send_message_to_user not found.',
], ids=['failed', 'unconfirmed', 'never ran'])
def test_4_a_send_that_reached_nobody_does_not_end_the_round(chat, receipt):
    s = chat.build(ASK_STEP)
    assert chat.route(s, receipt) is chat.verifier(s)


# ── 5. a plain answer mid-flow ───────────────────────────────────────────────

def test_5_a_send_that_asks_nothing_still_goes_to_the_verifier(chat):
    s = chat.build(ASK_STEP)
    assert chat.route(s, _delivered(), expects_reply=False) is chat.verifier(s)


def test_5_a_plain_send_mid_flow_is_judged_and_the_next_step_runs(chat):
    """expects_reply false on step 1 of two: the verifier is still asked,
    and step 2 is dispatched in the same turn."""
    s = chat.build(ASK_STEP)
    chat.wire.answers['Assistant'] = in_order(
        _message((SEND, {'text': STATEMENT, 'expects_reply': False})),
        {'content': 'Wear light cotton today, and carry an umbrella after 4 pm.'})
    r = chat.say(s, 'hello')
    assert r.told[:1] == [STATEMENT], r.told
    assert r.seats[:2] == ['Assistant', VERIFIER], r.seats
    assert any('Action #2:' in str(m.get('content') or '') for m in r.messages
               if isinstance(m, dict)), 'the next step was not started in the same turn'
    assert not person_waits_on(s.up, 1, chat.flow(s))


# ── 5b. a message that asks nothing, with a 'pending' verdict behind it ──────
#
# rv_9c04, findings A and B.  'pending' is also a step's plain "not done
# yet".  The reader that counts a declared delivery as a question on a
# 'pending' verdict (_reuse_window_holds_an_ask) ended the round on a message
# that asked nothing, and held a step on a statement.  Both places now read
# what the send itself declared (_reuse_runs_alone), as the loop's nudge and
# its no-driver break do.

@pytest.mark.parametrize('nudged', ['writes a line', 'sends again'])
def test_5_a_plain_send_then_pending_then_the_steps_save_is_judged(chat, nudged, caplog):
    """The live order of 16 Dec 01:33 IST: a plain message, 'pending', then
    the step's own save.  The save's result goes to the verifier, which
    closes the step: no round ends "with its question out", nothing nudges
    the agent, and the person gets one message for the step.

    RED before: the save's result ended the round, nothing was held, the
    loop nudged and the agent ran again (and sent again, when it is a model
    that sends when nudged)."""
    rr = chat.rr
    s = chat.build(SAVE_STEP)
    n = {'i': 0}

    def later(body):
        n['i'] += 1
        if nudged == 'sends again':
            return _message(_plain(f'Here is the joke once more ({n["i"]}).'))
        return {'content': f'The city is saved ({n["i"]}).'}

    chat.wire.answers['Assistant'] = in_order(
        _message(_plain('Why did the cloud stay home? It felt under the weather.')), later)
    chat.wire.answers['Helper'] = in_order(
        _message(HOME_SAVE_CALL), {'content': 'The save ran.'})
    chat.wire.answers[VERIFIER] = in_order(
        chat.h.verdict('pending'), chat.h.verdict('completed'))
    with caplog.at_level('INFO'):
        r = chat.say(s, 'my home city is Chennai, tell me a joke')
    assert results_of(every_list(s), SAVE), 'precondition: the save ran'
    step2 = next((i for i, m in enumerate(r.messages) if isinstance(m, dict)
                  and 'Action #2:' in str(m.get('content') or '')), None)
    assert step2 is not None, f'the verifier never closed the step: {r.seats}'
    step1 = r.messages[:step2]
    ended = [x.getMessage() for x in caplog.records
             if 'with its question out' in x.getMessage()]
    assert not ended, f'a round ended on a message that asked nothing: {ended}'
    nudges = sum(1 for m in step1 if isinstance(m, dict)
                 and m.get('content') == rr._REUSE_AUTONOMY_NUDGE)
    assert nudges == 0, f'{nudges} nudge(s) after the save: {r.seats}'
    assert r.seats[:4] == ['Assistant', VERIFIER, 'Helper', VERIFIER], r.seats
    assert len(results_of([step1], SEND)) == 1, (
        f'the person got more than one message for the step: {r.told}')


def test_5_a_statement_is_never_the_question_a_tool_step_waits_on(chat):
    """A progress line, 'pending', the Helper, then the agent's final answer:
    nobody was asked anything, so the step is not held, no question is open,
    and the person's next message is not handed over as a reply to it.

    RED before: the turn's exit recorded the progress line as the step's
    question and blocked the step."""
    rr = chat.rr
    s = chat.build(SAVE_STEP)
    chat.wire.answers['Assistant'] = in_order(
        _message(_plain(PROGRESS)),
        {'content': '@user {"message2userfinal": "I will keep Chennai as your home city."}'})
    chat.wire.answers['Helper'] = in_order({'content': 'Working on it.'})
    chat.wire.answers[VERIFIER] = in_order(chat.h.verdict('pending'))
    r = chat.say(s, 'my home city is Chennai')
    assert r.told[:1] == [PROGRESS], f'precondition: the progress line went out: {r.told}'
    assert r.seats[:2] == ['Assistant', VERIFIER], r.seats
    assert not person_waits_on(s.up, 1, chat.flow(s)), (
        'a step that asked nothing waits for the person')
    assert not ledger_open_ask(s.up, 1, chat.flow(s)), (
        f'a statement was recorded as the question: {ledger_open_ask(s.up, 1, chat.flow(s))}')

    chat.wire.answers['Assistant'] = in_order({'content': 'It is ten past four.'})
    r2 = chat.say(s, 'what time is it?', request_id=RID_REPLY)
    assert rr._REUSE_REPLY_PREFACE not in last_text(r2.sent[0].body), (
        "the person's next message was read as a reply to the progress line")


# ── 6. a turn nobody can answer ──────────────────────────────────────────────

@pytest.mark.parametrize('request_id', [DAEMON_RID, ''], ids=['goal turn', 'no id'])
def test_6_a_turn_that_is_not_a_persons_keeps_its_route(chat, request_id):
    """A goal's turn, and a timed run that carries no id: as before."""
    s = chat.build(ASK_STEP)
    assert chat.route(s, _delivered(request_id), request_id=request_id) is chat.verifier(s)


def test_6_a_goal_turn_makes_the_same_calls_and_the_same_hand_off(
        chat, monkeypatch, idle_desktop):
    """idle_desktop: a goal's turn stops between rounds while a person uses
    this computer, which is not what is under test."""
    rr = chat.rr
    handed = []
    monkeypatch.setattr(rr, '_reuse_hand_background_ask',
                        lambda up, aid, asked, *a, **k: handed.append((aid, k.get('request_id'))))
    s = chat.build(ASK_STEP)
    chat.wire.answers['Assistant'] = _then_wrong(_ask(Q_CITY))
    r = chat.say(s, 'tick', request_id=DAEMON_RID)
    assert r.seats[:2] == ['Assistant', VERIFIER], r.seats
    assert handed and set(handed) == {(1, DAEMON_RID)}, handed


# ── 7. words the person sent while the turn ran ──────────────────────────────

def test_7_words_sent_while_busy_are_read_once_and_not_lost(chat):
    """They arrive at the very round boundary where the question's receipt
    is the tail.  A person's new words are a genuine reason to go on: they
    join the turn as the person's message and the Assistant reads them, once.
    Had the selection ended the round on them, they would go back to the
    waiting turn (helper.joins_kept_words); either way one home, never none."""
    rr = chat.rr
    s = chat.build(ASK_STEP)
    kept = [{'words': LATE_WORDS, 'open_mic': False}]
    given_back = []

    def take(user_prompt):
        tail = s.group.messages[-1] if s.group.messages else None
        if kept and rr._reuse_is_tool_result(tail) and results_of([list(s.group.messages)], SEND):
            return [((user_prompt, 'chat'), kept.pop())]
        return []

    chat.wire.answers['Assistant'] = in_order(
        _message(_ask(Q_CITY)), {'content': 'I will give it in Celsius.'})
    with mock.patch.object(hh, 'take_kept_words', side_effect=take), \
            mock.patch.object(hh, 'give_back_kept_words', side_effect=given_back.extend):
        r = chat.say(s, 'hello')
    assert not kept, 'precondition: the words arrived at the round after the send'
    joined = [m for m in s.group.messages
              if isinstance(m, dict) and m.get('content') == LATE_WORDS]
    assert len(joined) == 1 and not given_back, (len(joined), given_back)
    readers = [x for x in r.sent if LATE_WORDS in json.dumps(x.body.get('messages'))]
    assert readers and readers[0].seat == 'Assistant', r.seats
    assert r.told[:1] == [Q_CITY]


# ── 8. a round the loop starts later in the same turn ────────────────────────

@pytest.mark.parametrize('steer', ['fab', 'synthesis', 'nudge'])
def test_8_a_round_started_after_the_question_still_gets_its_model_call(chat, steer):
    """The question's receipt ends ITS round only.  A round the turn loop
    starts afterwards (a refused completion's steer, the synthesis steer,
    the autonomy nudge) begins with that line as the tail, so its seat is
    still asked."""
    rr = chat.rr
    text = {'fab': PARENT_LONE_SEND_STEER, 'synthesis': rr._REUSE_SYNTHESIS_STEER,
            'nudge': rr._REUSE_AUTONOMY_NUDGE}[steer]
    s = chat.build(ASK_STEP)
    chat.wire.answers['Assistant'] = in_order(
        _message(_ask(Q_CITY)), {'content': 'The question is with the person.'})
    first = chat.say(s, 'hello')
    assert first.told == [Q_CITY], 'precondition: the question is in the window'
    asked = chat.h.ask_helper(s, text=text)
    assert asked, 'the round started after the question got no model call'


# ── 9. a silent turn, and the typed refusal ──────────────────────────────────

def test_9_a_silent_turn_and_a_typed_refusal_are_unchanged(chat):
    s = chat.build(ASK_STEP)
    chat.wire.answers['Assistant'] = in_order(_message((SILENT, {})), {'content': AGAIN})
    r = chat.say(s, HEARD, open_mic=True)
    assert agent_tools.is_silent_turn(r.reply), repr(r.reply)
    assert r.seats == ['Assistant'] and r.told == [], (r.seats, r.told)

    # A typed turn that calls the tool anyway: the refusal is a tool result
    # with no question out, so the round goes on and the turn is answered.
    chat.wire.answers['Assistant'] = in_order(
        _message((SILENT, {})), {'content': 'It is 31 degrees and humid in Chennai.'})
    r2 = chat.say(s, 'what is the weather?', request_id='rq-turnend-typed-3')
    assert not agent_tools.is_silent_turn(r2.reply), 'a typed turn went silent'
    assert len(r2.seats) >= 2, f'the turn ended on the refused call: {r2.seats}'
    assert isinstance(r2.reply, str) and r2.reply.strip()


# ── the turn that carries the person's reply ─────────────────────────────────
#
# Not in the review's nine.  A step whose words name no tool but the send,
# asking again on the turn that carries the reply to its earlier question
# (rv_9c04 finding C: 31 of 56 questions held live, 15 to 16 Dec): the turn
# ends at the new question too.  The turn's exit records the reply first and
# then holds the new question, by the rule a sub-step's question already
# follows (_reuse_hold_substeps_for_the_reply), so the next reply answers
# the question the person saw last.
# A step that names another tool keeps its verdict on that turn: it
# completes on the reply in hand once its tool has run after it (pinned
# since 24 Nov), and ending its round at a second question opens the
# name-ask loop rv_382c traced.

def test_a_reply_turn_that_asks_again_ends_at_the_new_question(chat):
    """RED before: one StatusVerifier call after the second question."""
    s = chat.build(ASK_STEP)
    chat.wire.answers['Assistant'] = _then_wrong(_ask(Q_CITY))
    _ended_at_its_question(chat, s, chat.say(s, 'hello'), Q_CITY)

    chat.wire.answers['Assistant'] = _then_wrong(_ask(Q_AGAIN))
    r2 = chat.say(s, 'Chennai', request_id=RID_REPLY)
    _ended_at_its_question(chat, s, r2, Q_AGAIN, request_id=RID_REPLY)
    said = [str(a) for a in (recorded_answers(s.up, 1, chat.flow(s)) or [])]
    assert said == ['Chennai'], f'the first reply was not recorded: {said}'

    # The next turn's words answer the question the person saw last.
    chat.wire.answers['Assistant'] = in_order({'content': 'Thank you, that is all I need.'})
    r3 = chat.say(s, 'T. Nagar', request_id='rq-turnend-reply-3')
    seed = last_text(r3.sent[0].body)
    assert chat.rr._REUSE_REPLY_PREFACE in seed and Q_AGAIN in seed, (
        'the third turn was not read against the second question')
    assert Q_CITY not in seed, 'the third turn was read against the first question'
    assert chat.rr.user_tasks[s.up].current_action > 1, (
        'the step did not complete on the reply to its second question')


def test_a_reply_turn_that_only_thanks_is_judged_and_the_step_completes(chat):
    """The reply turn of the same step, with a message that asks nothing:
    the earlier question is not a question of THIS turn, so the round does
    not end on it; the verifier is asked and the step completes on the
    reply."""
    s = chat.build(ASK_STEP)
    chat.wire.answers['Assistant'] = _then_wrong(_ask(Q_CITY))
    _ended_at_its_question(chat, s, chat.say(s, 'hello'), Q_CITY)

    chat.wire.answers['Assistant'] = in_order(
        _message(_plain('Thank you, Chennai it is.')), {'content': 'Wear light cotton today.'})
    r2 = chat.say(s, 'Chennai', request_id=RID_REPLY)
    assert r2.seats[:2] == ['Assistant', VERIFIER], r2.seats
    assert not person_waits_on(s.up, 1, chat.flow(s)), (
        'the step still waits although the person answered')
    assert chat.rr.user_tasks[s.up].current_action > 1, 'the step did not complete on the reply'


def test_a_read_step_that_asks_again_on_the_reply_is_done_on_the_reply(chat):
    """Pinned by test_a_tool_step_that_asked_holds_for_the_reply.py at the
    gate; here through the real selector: the answer is in hand and the read
    ran after it, so the step completes instead of waiting on a second ask."""
    s = chat.build(READ_STEP, BANKED_READ)
    chat.wire.answers['Assistant'] = _then_wrong(READ_CALL, _ask(Q_HOME))
    _ended_at_its_question(chat, s, chat.say(s, 'hello'), Q_HOME)

    chat.wire.answers['Assistant'] = in_order(
        _message(READ_CALL, _ask(Q_AGAIN)), {'content': 'Thank you, noted.'})
    r2 = chat.say(s, 'Chennai', request_id=RID_REPLY)
    assert not person_waits_on(s.up, 1, chat.flow(s)), (
        'the step waits again although the person already answered')
    assert chat.rr.user_tasks[s.up].current_action > 1, 'the step did not complete on the reply'
    assert r2.seats[:2] == ['Assistant', VERIFIER], r2.seats


# ── a step the verifier split into sub-steps (rv_90ab finding 1) ─────────────
#
# A sub-step is closed only on a verdict (_reuse_complete_pending_subtask,
# from _advance_or_steer).  An ask-only step that ends its reply turn's round
# at a new question gets none, so the sub-step the reply finished stayed in
# progress, and the next turn's verdict closed IT and ordered the sub-step
# whose question the person had just answered.  A step with sub-steps still
# to run keeps its verdict on the reply turn; one with none ends at its new
# question as above.

SPLIT_STEP = ('send_message_to_user: ask the person which city they want the '
              'weather for, then which part of that city they are in, then '
              'thank them')
SPLIT_SAVE_STEP = (SPLIT_STEP + ', and save_data_in_memory what they said under '
                   'the key home_city')
SUB_STEPS = [
    {'subtask_id': '1.1', 'description': 'Ask the person which city they want'},
    {'subtask_id': '1.2', 'description': 'Ask the person which part of that city they are in'},
    {'subtask_id': '1.3', 'description': 'Thank the person for telling you'}]
THANKS = 'Thank you, that is all I need.'
RID_PART = 'rq-turnend-reply-3'


def _splits_the_step(body):
    """The verifier's 'requires_breakdown' with its sub-steps (the shape the
    loop's [BREAKDOWN] block persists)."""
    return {'content': json.dumps({'status': 'requires_breakdown', 'action_id': 1,
                                   'subtasks': SUB_STEPS, 'message': 'split'})}


def _does_the_newest_order(rr, opening):
    """An Assistant that does a "Work on subtask: ..." order as written, and
    answers a turn's first message with ``opening``."""
    order = rr._REUSE_SUBTASK_STEER_PREFIX

    def answer(body, n):
        text = last_text(body)
        if order in text:
            what = text.rsplit(order, 1)[1]
            if 'which city' in what:
                return _message(_ask(Q_CITY))
            if 'which part' in what:
                return _message(_ask(Q_AGAIN))
            return _message(_plain(THANKS))
        if 'Action #2:' in text:
            return {'content': 'Wear light cotton today.'}
        return opening
    return answer


def _sub_steps(rr, s):
    return {t.task_id: str(getattr(t.status, 'name', t.status))
            for t in rr.user_ledgers.get(s.up).tasks.values()
            if getattr(t, 'parent_task_id', None) == 'action_1'}


@pytest.mark.parametrize('step', [SPLIT_STEP, SPLIT_SAVE_STEP],
                         ids=['names only the send', 'names a save too'])
def test_a_split_step_never_asks_again_what_the_person_just_answered(chat, step):
    """Three turns of a step split into 1.1 ask the city, 1.2 ask which part,
    1.3 thank.  Turn 1 asks the city.  Turn 2 brings the answer and the agent
    asks which part at once.  Turn 3 brings that answer: the person is
    thanked, and is not asked which part a second time.

    RED before, for the step that names only the send: turn 2's round ended
    at the new question with no verdict, 1.1 stayed in progress, and turn 3's
    verdict closed 1.1 and ordered "Ask the person which part of that city
    they are in" again.  The step that also names a save is the control: it
    kept its verdict on turn 2 and was never asked twice."""
    rr = chat.rr
    s = chat.build(step)
    chat.wire.answers['Assistant'] = _does_the_newest_order(
        rr, {'content': 'I will start with the city.'})
    chat.wire.answers['Helper'] = in_order({'content': 'Working on it.'})
    chat.wire.answers[VERIFIER] = in_order(_splits_the_step, chat.h.verdict('completed'))
    r1 = chat.say(s, 'hello')
    assert r1.told == [Q_CITY] and person_waits_on(s.up, 1, chat.flow(s)), (
        f'precondition: turn 1 asked the city and waits: {r1.told}, {r1.seats}')
    assert _sub_steps(rr, s).get('1.1') == 'IN_PROGRESS', _sub_steps(rr, s)

    chat.wire.answers['Assistant'] = _does_the_newest_order(rr, _message(_ask(Q_AGAIN)))
    chat.wire.answers[VERIFIER] = in_order(chat.h.verdict('completed'))
    r2 = chat.say(s, 'Chennai', request_id=RID_REPLY)
    assert r2.told[-1:] == [Q_AGAIN], f'precondition: turn 2 asked which part: {r2.told}'
    after_two = _sub_steps(rr, s)

    chat.wire.answers['Assistant'] = _does_the_newest_order(
        rr, {'content': 'T. Nagar, noted.'})
    r3 = chat.say(s, 'T. Nagar', request_id=RID_PART)
    orders = [str(m.get('content')) for m in r3.messages if isinstance(m, dict)
              and str(m.get('content') or '').startswith(rr._REUSE_SUBTASK_STEER_PREFIX)]
    assert Q_AGAIN not in r3.told, (
        f'the person answered "which part" and was asked it again: told '
        f'{r3.told}, orders {orders}, sub-steps after turn 2 {after_two}')
    assert VERIFIER in r2.seats, (
        f'a step with sub-steps still to run got no verdict on its reply '
        f'turn: {r2.seats}')
    assert after_two.get('1.1') == 'COMPLETED', (
        f'the sub-step the reply finished was not closed on that turn: {after_two}')


def test_a_split_step_that_writes_a_line_before_its_question_is_thanked_on_the_reply(chat):
    """The same three turns when the agent writes a line to the group before
    it asks "which part".  That line gets the turn's verdict, which closes
    the answered sub-step (1.1); the new question then ends the round with
    no second verdict, so its own sub-step (1.2) stays open for the answer.
    Turn 3 brings that answer: nobody is asked twice, the person is thanked,
    and no sub-step is closed without having run.

    RED on the first cut of rv_90ab's fix (hartos-94's ruling, 16 Dec): a
    split step kept EVERY verdict on its reply turn, so turn 2 took two.
    The second closed 1.2 while its question was still unanswered, and turn
    3's verdict closed the thank-you (1.3) unrun: the person was sent
    nothing.  The verdict is kept only while this turn's reply has had no
    'completed' verdict yet."""
    rr = chat.rr
    s = chat.build(SPLIT_STEP)
    chat.wire.answers['Assistant'] = _does_the_newest_order(
        rr, {'content': 'I will start with the city.'})
    chat.wire.answers['Helper'] = in_order({'content': 'Working on it.'})
    chat.wire.answers[VERIFIER] = in_order(_splits_the_step, chat.h.verdict('completed'))
    r1 = chat.say(s, 'hello')
    assert r1.told == [Q_CITY], f'precondition: {r1.told}'

    chat.wire.answers['Assistant'] = _does_the_newest_order(rr, {'content': 'Chennai, noted.'})
    chat.wire.answers[VERIFIER] = in_order(chat.h.verdict('completed'))
    r2 = chat.say(s, 'Chennai', request_id=RID_REPLY)
    assert r2.told[-1:] == [Q_AGAIN], f'precondition: turn 2 asked which part: {r2.told}'
    after_two = _sub_steps(rr, s)

    chat.wire.answers['Assistant'] = _does_the_newest_order(
        rr, {'content': 'T. Nagar, noted.'})
    r3 = chat.say(s, 'T. Nagar', request_id=RID_PART)
    after_three = _sub_steps(rr, s)
    record = (f'verdicts on turn 2 = {r2.seats.count(VERIFIER)}, sub-steps after '
              f'turn 2 = {after_two}, told on turn 3 = {r3.told}, sub-steps '
              f'after turn 3 = {after_three}')
    print(f'LINE-FIRST record: {record}')
    assert Q_AGAIN not in r3.told, (
        f'the person answered "which part" and was asked it again: {record}')
    assert after_two.get('1.2') != 'COMPLETED', (
        f'the sub-step that asked "which part" was closed on the turn that '
        f'asked it, before the person answered: {record}')
    assert THANKS in r3.told, (
        f'the person answered the last question and was not thanked: {record}')
    assert after_three.get('1.3') == 'COMPLETED', (
        f'the thank-you sub-step did not finish on the turn that sent it: {record}')
