"""A person's turn whose step has its reply written ends at the first
'pending' verdict.

Live, 23 Dec 2026, agent on a conversation step (its words name no tool): the
Assistant wrote the reply, the StatusVerifier answered 'pending' because the
step waits for the person, and the round went Helper, Assistant,
StatusVerifier again until its limit.  A plain reply took 9 model calls and
the first written reply was already there after 2.

Two places drove the extra calls, and both read one rule now
(reuse_recipe._reuse_written_reply_stands): the speaker selection, which
handed 'pending' to the Helper, and the [UNDER-REPORTED] block, which posted
up to two steers after a round that ended.  What happens to the step (held on
its question, or finished with its answer) is decided where it was.

The turns run the REAL group, selector, autogen and wire hook through
rr.chat_agent; only the model server is scripted.

    python -m pytest tests/unit/test_a_written_reply_ends_the_round_at_pending.py -q
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

pytest.importorskip('autogen', reason='autogen not installed')
pytest.importorskip('httpx')

from hartos.lifecycle_hooks import person_waits_on  # noqa: E402
from tests.unit.test_create_loop_end_to_end import create_env  # noqa: E402,F401
from tests.unit.test_a_steered_helper_is_made_to_call_the_tool_it_owes import (  # noqa: E402,F401
    _client_code, h, in_order)
from tests.unit.test_the_agent_may_stay_silent_on_speech_not_for_it import (  # noqa: E402,F401
    _a_clean_thread, real)
from tests.unit.test_a_turn_ends_when_its_question_is_out import (  # noqa: E402,F401
    BANKED_READ, DAEMON_RID, VERIFIER, chat)

TALK_STEP = ("Take the word the person gives and reply with how it sounds and "
             "one short sentence that uses it")
SAVE_STEP = "save_data_in_memory: save the person's home city under the key home_city"
QUESTION = 'Which word would you like to practise today?'
ANSWER = 'Amma sounds like am and maa. Amma is cooking rice today.'
REWRITE = 'WRITTEN-AGAIN-AFTER-THE-REPLY-STOOD'
PROGRESS = 'One moment, I am looking up your city.'


def _writes(chat, first, status='pending'):
    """The Assistant writes ``first`` and says REWRITE if asked again; every
    verdict is ``status``."""
    chat.wire.answers['Assistant'] = in_order({'content': first}, {'content': REWRITE})
    chat.wire.answers['Helper'] = in_order({'content': 'There is no tool to run for this.'})
    chat.wire.answers[VERIFIER] = in_order(chat.h.verdict(status))


def _steers(chat, r):
    return sum(1 for m in r.messages if isinstance(m, dict)
               and m.get('content') == chat.rr._REUSE_UNDER_REPORT_STEER)


def _step_calls(r):
    """The seats asked before the next step's own dispatch, if any."""
    return [x.seat for x in r.sent
            if not any('Action #2:' in str(m.get('content') or '')
                       for m in x.body.get('messages') or [])]


@pytest.fixture(autouse=True)
def _no_steers_spent(chat):
    """The steer count is the process's own, by session and step, and every
    test here is the same session: spent steers would hide a missing check."""
    chat.rr._reuse_pending_counts.clear()


def test_a_written_question_is_two_calls_and_the_step_waits(chat):
    s = chat.build(TALK_STEP)
    _writes(chat, QUESTION)
    r = chat.say(s, 'hello')
    assert _step_calls(r) == ['Assistant', VERIFIER], r.seats
    assert _steers(chat, r) == 0
    assert QUESTION in str(r.reply), repr(r.reply)


def test_the_reply_is_the_first_one_written(chat):
    s = chat.build(TALK_STEP)
    _writes(chat, ANSWER)
    r = chat.say(s, 'amma')
    assert _step_calls(r) == ['Assistant', VERIFIER], r.seats
    assert _steers(chat, r) == 0
    assert ANSWER in str(r.reply), repr(r.reply)


@pytest.mark.parametrize('step, banked', [
    (SAVE_STEP, None),
    (TALK_STEP, BANKED_READ),
], ids=['the words name a tool', 'the saved calls hold a tool'])
def test_a_step_with_a_tool_to_run_still_reaches_the_helper(chat, step, banked):
    s = chat.build(step, banked)
    _writes(chat, PROGRESS)
    r = chat.say(s, 'my city is Chennai')
    assert r.seats[:3] == ['Assistant', VERIFIER, 'Helper'], r.seats


def test_an_error_verdict_still_reaches_the_helper(chat):
    s = chat.build(TALK_STEP)
    _writes(chat, ANSWER, status='error')
    r = chat.say(s, 'amma')
    assert r.seats[:3] == ['Assistant', VERIFIER, 'Helper'], r.seats


def test_a_goal_turn_keeps_its_route(chat):
    s = chat.build(TALK_STEP)
    _writes(chat, ANSWER)
    r = chat.say(s, 'amma', request_id=DAEMON_RID)
    assert r.seats[:3] == ['Assistant', VERIFIER, 'Helper'], r.seats


def test_an_answer_of_an_earlier_turn_does_not_stand(chat):
    """The second turn writes nothing for the person (a hand-off to the
    Helper), so the first turn's words do not end its round."""
    s = chat.build(TALK_STEP)
    _writes(chat, QUESTION)
    chat.say(s, 'hello')
    chat.wire.answers['Assistant'] = in_order({'content': '@Helper please check this step.'})
    r = chat.say(s, 'amma', request_id='rq-written-2')
    assert 'Helper' in r.seats, r.seats


def test_the_step_waits_on_its_question_and_moves_on_the_answer(chat):
    """What the rounds decided about the step, before and after: a written
    question holds it for the person, and the turn that carries their answer
    moves the flow on."""
    s = chat.build(TALK_STEP)
    _writes(chat, QUESTION)
    chat.say(s, 'hello')
    assert person_waits_on(s.up, 1, chat.flow(s)), 'the step does not wait'
    assert chat.rr.user_tasks[s.up].current_action == 1

    _writes(chat, ANSWER)
    r = chat.say(s, 'amma', request_id='rq-written-2')
    assert chat.rr.user_tasks[s.up].current_action == 2, 'the step did not finish'
    assert not person_waits_on(s.up, 1, chat.flow(s))
    assert any(ANSWER in str(m.get('content') or '') for m in r.messages
               if isinstance(m, dict))


def test_a_progress_line_ends_the_turn_when_no_tool_is_named(chat):
    """Accepted in review: a step that names no tool, in its words or its
    saved calls, has nothing for the Helper to run, so whatever the Assistant
    wrote is the reply, a line that promises a lookup included."""
    s = chat.build(TALK_STEP)
    _writes(chat, PROGRESS)
    r = chat.say(s, 'amma')
    assert _step_calls(r) == ['Assistant', VERIFIER], r.seats
    assert PROGRESS in str(r.reply), repr(r.reply)


def test_the_warning_counts_the_steers_that_were_sent(chat, caplog):
    import logging
    s = chat.build(TALK_STEP)
    _writes(chat, ANSWER)
    with caplog.at_level(logging.WARNING):
        chat.say(s, 'amma')
    said = [m.getMessage() for m in caplog.records if '[UNDER-REPORTED]' in m.getMessage()]
    assert said and all('after 0 steers' in x for x in said), said
