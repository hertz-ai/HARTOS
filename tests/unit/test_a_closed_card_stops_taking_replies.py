"""A step that waits on a card stops waiting once that card is closed.

LIVE 16 Dec 2026 00:33 IST, installed build #52, recipe agent Reel Studio.
On 10 Dec its build put a file card to its person and step 1 was held for
the answer.  The node restarted several times.  The tablet showed "This
question has closed." (the ask store lives in one process and a restart
forgets it).  Six days later the person typed a NEW request, and the gate
logged "action 1 waits for the person in the ledger with no gate flag
(restart between the ask and the reply); taking the reply for it": the new
request was recorded as the answer to the closed question.

Nothing told the ledger that the card had closed: person_waits_on read only
the ledger's ask record.  Now the ask record keeps the id of the card the
step was held on, and person_waits_on reads that card through the one reader
(person_ask.ask_state): open or answered keeps the wait; dismissed, expired
or not found ends it and the ask is marked abandoned, so every other reader
of the open ask agrees and a later question of the step opens a new ask.

An ask record with no card (a question asked in the chat) is as before: it
still waits across a restart.

CREATE only.  REUSE is NOT covered and behaves as before: its recorder
(_reuse_record_ask_in_window) writes the ask first, with no card, so the
hold's own record is a no-op and no REUSE ask names a card.  A REUSE step
whose card closed still waits and takes the next reply.  The REUSE tests
here pin that, through the real order (_reuse_note_ask_and_wait); whether
REUSE keeps the card is the owner's call (review of 662a9df10, M1).

One known regression is pinned as it is, not as intended (M2, with the
owner): a step that put a card and then sent a chat question loses the chat
answer after a restart.

Driven through the real hold (create_recipe._hold_for_the_person, REUSE's
_reuse_note_ask_and_wait), the real ask_person tool and ask store, the real
resume gate, a real ledger and a registered group chat.  Only what leaves
the node is recorded instead of sent (test_person_ask's ``legs``).

    python -m pytest tests/unit/test_a_closed_card_stops_taking_replies.py -q
"""
from __future__ import annotations

import json
import logging
import tempfile
from types import SimpleNamespace

import pytest

from tests.unit.test_person_ask import _no_open_asks, legs  # noqa: F401
from tests.unit.test_completion_needs_real_work import _call, _result
from tests.unit.test_an_unfinished_agent_never_takes_the_persons_words import (
    _helpers)

USER, PID = '10202', '9916'
UP = f'{USER}_{PID}'
STEP = 'ask_person: ask for the clips of the reel'
CLIPS = {'type': 'file_request', 'title': 'Send me the clips for your reel',
         'description': 'Which clips should I use for your reel?',
         'purpose': 'reel_source', 'accept': 'video', 'max_files': 5}
POST = {'type': 'approval', 'action': 'post_the_reel',
        'description': "Post today's reel?"}
ASKED_IN, NEXT_TURN, LATER_TURN = 'user-request-8', 'user-request-9', 'user-request-10'
NEW_REQUEST = 'Make a 20 second reel.'
GOAL = 'Make short reels from the clips its person sends.'
LABEL = '"Reel Studio"'
BUILD_CHATTER = 'Working on the reel plan from the saved steps.'


@pytest.fixture
def env(legs):  # noqa: F811
    from agent_ledger.core import SmartLedger, TaskStatus, add_actions_to_ledger
    from flask import Flask
    from hartos import create_recipe as cr
    from hartos import lifecycle_hooks as L
    from hartos import reuse_recipe as rr
    L.clear_action_states(UP)
    ledger = SmartLedger(agent_id=PID, session_id=f'{UP}_closedask',
                         ledger_dir=tempfile.mkdtemp(prefix='closedask_'))
    add_actions_to_ledger(ledger, [{'action': 'say hello', 'action_id': 1},
                                   {'action': STEP, 'action_id': 3}], flow_id=0)
    L.register_ledger_for_session(UP, ledger)
    cr.user_ledgers[UP] = ledger
    cr.user_tasks[UP] = SimpleNamespace(current_action=3)
    cr.request_id_list[UP] = ASKED_IN
    gc = SimpleNamespace(messages=[], agents=[])
    L.register_groupchat_for_session(UP, gc)
    ledger.tasks['action_3'].status = TaskStatus.IN_PROGRESS
    L.safe_set_state(UP, 3, L.ActionState.IN_PROGRESS, 'working')
    with Flask(__name__).app_context():
        yield SimpleNamespace(L=L, cr=cr, rr=rr, ledger=ledger, gc=gc,
                              task=ledger.tasks['action_3'], Status=TaskStatus)
    L.clear_action_states(UP)
    cr.initialise_current_flow_to_zero(UP)
    with L._state_lock:
        L._ledger_registry.pop(UP, None)
        L._groupchat_registry.pop(UP, None)
    for store in (cr.user_tasks, cr.request_id_list, cr.user_ledgers,
                  rr.user_tasks, rr.request_id_list):
        try:
            del store[UP]
        except Exception:
            pass


def _dispatch():
    return {'role': 'user', 'name': 'ChatInstructor',
            'content': f'Execute Action 3: {STEP} ,Latest User message: '}


def _put_card(env, component, call_id='c1', turn=ASKED_IN):
    """The step's agent puts a card to its person with the real tool; its
    call and the tool's own result go in the step's window.  Returns the
    ask id."""
    from integrations.agent_engine import person_ask
    from tests.unit.tool_reply import reply_of
    _name, _desc, tool = person_ask.ask_person_tool(USER, PID, request_id=lambda: turn)
    body = reply_of(tool, json.dumps(component), 0)
    reply = json.loads(body)
    assert reply.get('status') == 'waiting_for_person', reply
    if not env.gc.messages:
        env.gc.messages.append(_dispatch())
    env.gc.messages += [_call(call_id, 'ask_person',
                              json.dumps({'component': json.dumps(component)})),
                        _result(call_id, body)]
    return reply['ask_id']


def _hold_on_a_card(env, component=None):
    """CREATE's hold of step 3 on its card, in the person's turn ASKED_IN."""
    ask_id = _put_card(env, dict(component or CLIPS))
    env.cr._hold_for_the_person(UP, 3, 'asked the person for the clips')
    assert env.L.person_waits_on(UP, 3, 0) is True
    assert (env.task.status, env.task.blocked_reason) == (
        env.Status.BLOCKED, 'input_required')
    return ask_id


def _session_is_new(env):
    """The session's in-memory task is new, so its gate flag is gone (an
    evicted session; a restart loses it too)."""
    env.cr.user_tasks[UP] = SimpleNamespace(current_action=3)


def _restart(env):
    """What a restart leaves: the ledger and the bell row, on disk.  The ask
    store, the gate flag, the action states and the chat window are gone."""
    from integrations.agent_engine import person_ask
    with person_ask._lock:
        person_ask._asks.clear()
    _session_is_new(env)
    env.L.clear_action_states(UP)
    env.gc.messages[:] = []


def _dismiss(env, ask_id):
    from integrations.agent_engine import person_ask
    assert person_ask.dismiss_ask(ask_id, USER)[1] == 200
    _session_is_new(env)


def _persons_turn(env, words, turn=NEXT_TURN):
    """A person's next message reaches the create loop's resume gate."""
    env.cr.request_id_list[UP] = turn
    return env.cr._resume_prior_user_input_block(UP, words)


def _entries(env):
    return list(env.task.context.get(env.L.ASK_DELIVERED_KEY) or [])


def _unfinished_agent_reply(env, words):
    """What /chat answers a person's turn to this unfinished agent, by the
    real rule of both resuming sites (_build_turn_input and
    _resumed_build_reply, taken from hart_intelligence_entry's source as the
    unfinished-agent tests take them), reading the real hold.  Returns (the
    text the build runs on, how recipe() is called, the reply)."""
    ns = {'build_holds_a_step_for_the_person':
          env.cr.build_holds_a_step_for_the_person}
    exec(_helpers(), ns)
    text, how = ns['_build_turn_input'](GOAL, words, USER, PID)
    return text, how, ns['_resumed_build_reply'](BUILD_CHATTER, USER, PID, LABEL)


# ── 1. The live case ──

@pytest.mark.parametrize('closed_by', ['a restart', 'the person dismissed it'])
def test_a_new_request_is_not_the_answer_to_a_closed_card(env, caplog, closed_by):
    from integrations.agent_engine import person_ask
    ask_id = _hold_on_a_card(env)
    if closed_by == 'a restart':
        _restart(env)
        assert person_ask.ask_state(ask_id, USER)['status'] == 'expired'
    else:
        _dismiss(env, ask_id)
        assert person_ask.ask_state(ask_id, USER)['status'] == 'dismissed'

    # The route into the build reads the hold first: the build runs on its
    # own saved input, never on the person's new words.
    with caplog.at_level(logging.INFO):
        text, how, reply = _unfinished_agent_reply(env, NEW_REQUEST)
    assert text == GOAL and how.get('text_is_the_persons') is False, (text, how)
    # The reply the person receives (F3): the existing unfinished-agent line.
    assert reply == (f'{LABEL} is not finished yet, so it cannot answer you. '
                     f'Its build ran again from its saved plan and is still '
                     f'not finished. Messages you send before it is finished '
                     f'are not given to it.')

    # A build turn that does carry their words takes no answer from them.
    assert _persons_turn(env, NEW_REQUEST) is False
    assert env.L.recorded_answers(UP, 3, 0) == []
    assert getattr(env.cr.user_tasks[UP], '_needs_user_input_action_id', None) is None

    # The ledger's ask is over for every reader, and says why.
    assert env.L.person_waits_on(UP, 3, 0) is False
    assert env.L.ledger_open_ask(UP, 3, 0) is None
    (entry,) = _entries(env)
    assert entry.get('abandoned') is True and not entry.get('answered'), entry
    assert env.task.verify_integrity()
    said = [r.getMessage() for r in caplog.records
            if 'Abandoned the open ask of action_3' in r.getMessage()]
    assert len(said) == 1, said
    assert ask_id in said[0] and 'gave up' not in said[0], said


# ── 2. Twins that stay as they were ──

def test_a_reply_while_the_card_is_open_is_still_the_answer(env):
    ask_id = _hold_on_a_card(env)
    _session_is_new(env)
    text, how, reply = _unfinished_agent_reply(env, 'the beach clips')
    assert text == 'the beach clips' and 'text_is_the_persons' not in how
    assert reply == BUILD_CHATTER
    assert _persons_turn(env, 'the beach clips') is True
    assert env.L.recorded_answers(UP, 3, 0) == ['the beach clips']
    assert env.task.status == env.Status.IN_PROGRESS
    (entry,) = _entries(env)
    assert entry.get('answered') and not entry.get('abandoned'), entry
    assert ask_id


def test_an_answered_card_keeps_its_step_waiting_for_the_card_answer(env):
    from integrations.agent_engine import person_ask
    ask_id = _hold_on_a_card(env, POST)
    assert person_ask.answer_ask(ask_id, {'decision': 'approve'}, USER)[1] == 200
    _session_is_new(env)
    assert person_ask.ask_state(ask_id, USER)['status'] == 'answered'
    assert env.L.person_waits_on(UP, 3, 0) is True
    (entry,) = _entries(env)
    assert not entry.get('abandoned') and not entry.get('answered'), entry
    # The card's answer still reaches the step, through its one writer.
    assert env.L.record_card_answers(UP, 3, 0, env.gc.messages) == 1
    assert env.L.ledger_open_ask(UP, 3, 0) is None
    assert _entries(env)[0].get('answered') is True


def test_a_chat_question_still_waits_across_a_restart(env):
    """No card: the ask record names none and is read as before (G5)."""
    assert env.L.mark_action_waiting_for_user(
        UP, 3, 'asked which clips in the chat', flow=0, asked_in=ASKED_IN,
        question='Which clips should I use?')
    _restart(env)
    assert env.L.person_waits_on(UP, 3, 0) is True
    assert _persons_turn(env, 'the beach clips') is True
    assert env.L.recorded_answers(UP, 3, 0) == ['the beach clips']
    (entry,) = _entries(env)
    assert entry.get('answered') and not entry.get('abandoned'), entry


def test_a_record_written_before_this_change_is_read_as_before(env):
    """An ask recorded by an older build carries no card: untouched."""
    _hold_on_a_card(env)
    context = dict(env.task.context)
    context[env.L.ASK_DELIVERED_KEY] = [
        {k: v for k, v in e.items() if k != 'card'} for e in _entries(env)]
    assert env.ledger.update_task_context('action_3', context)
    _restart(env)
    assert env.L.person_waits_on(UP, 3, 0) is True
    assert _persons_turn(env, 'the beach clips') is True


# ── 3. The step asks again: a new ask, and its answer is taken ──

def test_after_the_closed_ask_a_new_question_opens_a_new_ask(env):
    stale = _hold_on_a_card(env)
    _restart(env)
    assert _persons_turn(env, NEW_REQUEST) is False
    # The build's turn runs the step again (get_response_group's first
    # action start) and it puts its card again; the hold is taken again.
    env.L.safe_set_state(UP, 3, env.L.ActionState.IN_PROGRESS, 'first action start')
    assert env.task.status == env.Status.IN_PROGRESS
    fresh = _put_card(env, dict(CLIPS), call_id='c2', turn=NEXT_TURN)
    assert fresh != stale
    env.cr._hold_for_the_person(UP, 3, 'asked the person for the clips')
    old, new = _entries(env)
    assert old.get('abandoned') is True
    assert (new.get('request_id'), bool(new.get('answered')),
            bool(new.get('abandoned'))) == (NEXT_TURN, False, False), new
    assert env.L.ledger_open_ask(UP, 3, 0) == new
    assert env.L.person_waits_on(UP, 3, 0) is True
    # Their answer to the new question is taken, flag or no flag.
    _session_is_new(env)
    assert _persons_turn(env, 'the beach clips', turn=LATER_TURN) is True
    assert env.L.recorded_answers(UP, 3, 0) == ['the beach clips']
    assert env.task.verify_integrity()


# ── 4. Known regression, pinned as it is (review of 662a9df10, M2) ──

def _send_that_asks(env, text, call_id='s1', turn=ASKED_IN):
    """A send_message_to_user that asks, and its receipt, in the step's
    window after whatever it already holds."""
    env.gc.messages += [
        _call(call_id, 'send_message_to_user',
              json.dumps({'text': text, 'expects_reply': True})),
        _result(call_id, f'Message sent successfully to user with request_id: {turn}')]


def test_known_regression_a_chat_question_after_a_card_loses_its_answer_after_a_restart(env):
    """NOT intended behaviour.  A KNOWN REGRESSION of 662a9df10, awaiting the
    owner's ruling (review rv_662a, M2); pinned so a change to it is seen.

    The step put a file card and then sent a chat question.  The ask record
    names the card (step_open_card) while its question is the chat one
    (step_question_text).  After a restart the card reads closed, so the wait
    ends and the person's answer to the CHAT question is not taken and the
    ask is abandoned.  Before 662a9df10 the record named no card and that
    answer was taken.  The other choice (keep the card only when it is the
    step's newest open question) can bring the live 16 Dec case back, so the
    owner decides.  When they rule, this test changes with the code."""
    _put_card(env, dict(CLIPS))
    _send_that_asks(env, 'Which style do you want for the reel?')
    env.cr._hold_for_the_person(UP, 3, 'asked the person')
    (entry,) = _entries(env)
    assert entry.get('card') and entry.get('asked') == 'Which style do you want for the reel?'
    _restart(env)
    assert _persons_turn(env, 'the beach style') is False
    assert env.L.recorded_answers(UP, 3, 0) == []
    assert _entries(env)[0].get('abandoned') is True


# ── 5. REUSE is not covered: it behaves as before ──

def _reuse_hold_in_the_real_order(env):
    """REUSE's own order at a turn exit (_reuse_note_ask_and_wait): its
    recorder writes the ask of the step's window first, then the hold is
    taken.  The step put a card and sent a question that asks."""
    ask_id = _put_card(env, dict(CLIPS))
    _send_that_asks(env, 'Please send me the clips for your reel?')
    env.rr.user_tasks[UP] = SimpleNamespace(
        current_action=3, get_action=lambda index: STEP)
    env.rr.request_id_list[UP] = ASKED_IN
    assert env.rr._reuse_note_ask_and_wait(UP, 3, env.gc) is True
    assert env.rr._reuse_held_action(UP) == 3
    return ask_id


def test_reuse_is_unchanged_its_ask_names_no_card_and_a_closed_card_still_takes_the_reply(env):
    """What is TRUE today, not what is wanted: REUSE's recorder wrote the ask
    before the hold, with no card, so after a restart closed the card the
    step still waits and the next person turn resumes it.  REUSE's
    closed-card hole is open; covering it is the owner's call."""
    from integrations.agent_engine import person_ask
    ask_id = _reuse_hold_in_the_real_order(env)
    (entry,) = _entries(env)
    assert 'card' not in entry and entry.get('via') == 'send', entry
    _restart(env)
    env.rr.user_tasks[UP] = SimpleNamespace(current_action=3)
    assert person_ask.ask_state(ask_id, USER)['status'] == 'expired'
    assert env.L.person_waits_on(UP, 3, 0) is True
    assert env.rr._reuse_held_action(UP) == 3
    env.rr.request_id_list[UP] = NEXT_TURN
    assert env.rr._reuse_held_step_gate(UP, NEXT_TURN) is None
    assert env.task.status == env.Status.IN_PROGRESS, 'the reply resumed the step'
    assert env.L.ledger_open_ask(UP, 3, 0) is not None
    assert not _entries(env)[0].get('abandoned')


def test_reuse_resumes_a_held_step_while_its_card_is_open(env):
    _reuse_hold_in_the_real_order(env)
    env.rr.request_id_list[UP] = NEXT_TURN
    assert env.rr._reuse_held_step_gate(UP, NEXT_TURN) is None
    assert env.task.status == env.Status.IN_PROGRESS
    assert not _entries(env)[0].get('abandoned')
