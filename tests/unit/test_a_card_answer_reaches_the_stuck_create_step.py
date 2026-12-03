"""The answer on a paused goal's card reaches the CREATE step that asked, once
(B2b, step 5B).

A goal whose agent is still being built runs CREATE on its background turns
(daemon_<goal id>).  When such a step's window asks its person a question,
_ask_for_help parks the step and hands the goal to its person.  It now also
records the question as asked through the escalation (as REUSE records it),
so the goal's next turn, after the person answered on the card, takes that
answer as the step's reply: the held step resumes, the answer is recorded
under the card's request ('ask:<ask id>') and is the round's words, and the
completion judge accepts it.  Taken once: the record closes the ask.

The real create loop resume (_resume_prior_user_input_block, through
get_response_group up to its model round), _ask_for_help, the hand-off,
GoalManager, person_ask, a real ledger and a registered group chat whose
window holds the step's send (test_user_input_gate_terminal's own builder).
The model round is not run: the test stops at the round's first message.

    python -m pytest tests/unit/test_a_card_answer_reaches_the_stuck_create_step.py -q
"""
from __future__ import annotations

import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.unit import test_user_input_gate_terminal as _gate
from tests.unit.test_person_ask import _no_open_asks, _settle, legs  # noqa: F401

# The gate tests' own session and send builder, read off their module: a
# TestCase class held under any name here would be collected as this file's.
_UP = _gate._UP

GID = 'b2b-create-goal'
DAEMON = f'daemon_{GID}'
QUESTION = _gate.APersonsReplyToAnUnheldQuestionIsItsAnswer._QUESTION
STEP = 'ask the child which sound to practise'
GOAL_PROMPT = 'Build the agent now'


class _RoundStarted(BaseException):
    """Raised by the stand-in user seat: the model round is not this test's."""


def _config():
    from integrations.social.models import AgentGoal, db_session
    with db_session(commit=False) as db:
        goal = db.query(AgentGoal).filter_by(id=GID).first()
        return goal.status, dict(goal.config_json or {})


@pytest.fixture
def create_goal(legs, monkeypatch):  # noqa: F811
    from agent_ledger.core import SmartLedger, TaskStatus, add_actions_to_ledger
    from hartos import create_recipe
    from hartos import lifecycle_hooks as L
    from hartos.threadlocal import thread_local_data
    from integrations.social.models import AgentGoal, db_session
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', '10202')
    with db_session() as db:
        db.merge(AgentGoal(id=GID, goal_type='marketing', title='Teach the b sound',
                           description='', config_json={}, status='active',
                           created_by='system_bootstrap'))
    L.clear_action_states(_UP)
    ledger = SmartLedger(agent_id='probe', session_id=f'{_UP}_b2b',
                         ledger_dir=tempfile.mkdtemp(prefix='b2b_create_'))
    add_actions_to_ledger(ledger, [{'action': 'say Hello Arjun', 'action_id': 1},
                                   {'action': STEP, 'action_id': 3}], flow_id=0)
    L.register_ledger_for_session(_UP, ledger)
    create_recipe.user_ledgers[_UP] = ledger
    create_recipe.user_tasks[_UP] = SimpleNamespace(current_action=3)
    create_recipe.request_id_list[_UP] = DAEMON
    dispatch = {'role': 'assistant', 'name': 'ChatInstructor',
                'content': f'Execute Action 3: {STEP}'}
    send = _gate.APersonsReplyToAnUnheldQuestionIsItsAnswer._send
    gc = SimpleNamespace(messages=[dispatch, *send('s3', QUESTION, DAEMON)], agents=[])
    L.register_groupchat_for_session(_UP, gc)
    ledger.tasks['action_3'].status = TaskStatus.IN_PROGRESS
    L.safe_set_state(_UP, 3, L.ActionState.IN_PROGRESS, 'working')
    thread_local_data.set_request_id(DAEMON)
    yield SimpleNamespace(L=L, cr=create_recipe, ledger=ledger, gc=gc, legs=legs)
    thread_local_data.set_request_id(None)
    L.clear_action_states(_UP)
    create_recipe.initialise_current_flow_to_zero(_UP)
    with L._state_lock:
        L._ledger_registry.pop(_UP, None)
        L._groupchat_registry.pop(_UP, None)
    for store in (create_recipe.user_tasks, create_recipe.request_id_list,
                  create_recipe.user_ledgers, create_recipe.user_agents,
                  create_recipe.messages):
        try:
            del store[_UP]
        except Exception:
            pass


def _park(env):
    """The goal's turn gives the step up to its person (_ask_for_help on an
    autonomous run, the dispatcher's classifier saying so)."""
    from flask import Flask
    with Flask(__name__).app_context(), patch(
            'integrations.agent_engine.dispatch.is_current_request_autonomous',
            return_value=True):
        return env.cr._ask_for_help(_UP, 'probe', 3, STEP, 'it asked its person')


def _answer(words='the b sound'):
    from integrations.agent_engine import person_ask
    ask_id = _config()[1]['escalation']['ask_id']
    assert person_ask.answer_ask(ask_id, {'answer': words}, '10202')[1] == 200
    assert _config()[0] == 'active'
    return ask_id


def _goal_turn(env):
    """The goal's next CREATE turn, through get_response_group up to the
    words its model round would start with."""
    from flask import Flask
    posted = []

    def start_round(recipient=None, message=None, **_kw):
        posted.append(message)
        raise _RoundStarted()
    env.cr.user_agents[_UP] = (None, None, None, env.gc, None, None,
                               {'user': SimpleNamespace(initiate_chat=start_round)})
    env.cr.messages[_UP] = list(env.gc.messages)
    env.cr.request_id_list[_UP] = DAEMON
    with Flask(__name__).app_context(), patch.object(
            env.cr.helper_fun, 'bind_agents_to_turn_model', return_value=True):
        with pytest.raises(_RoundStarted):
            env.cr.get_response_group('gate_terminal', GOAL_PROMPT, 'probe')
    return posted[-1]


def test_a_background_create_step_records_its_question_as_asked_through_the_goal(
        create_goal):
    from agent_ledger.core import TaskStatus
    from core.agent_tools import is_help_pause
    env = create_goal
    reply = _park(env)
    assert is_help_pause(reply), reply
    ask = env.L.ledger_open_ask(_UP, 3, 0)
    assert ask is not None
    assert (ask.get('via'), ask.get('request_id')) == ('escalation', DAEMON), ask
    assert QUESTION in str(ask.get('question'))
    task = env.ledger.tasks['action_3']
    assert (task.status, task.blocked_reason) == (TaskStatus.BLOCKED, 'input_required')
    status, cfg = _config()
    assert status == 'paused' and cfg['escalation'].get('ask_id'), cfg


def test_the_resumed_create_turn_takes_the_cards_answer(create_goal):
    from agent_ledger.core import TaskStatus
    env = create_goal
    _park(env)
    ask_id = _answer()
    words = _goal_turn(env)
    assert words == 'the b sound', words
    key = f'{env.L.CARD_ANSWER_KEY}{ask_id}'
    assert env.L.recorded_answer_requests(_UP, 3, 0) == [('the b sound', key)]
    assert env.L.ledger_open_ask(_UP, 3, 0) is None, 'the answer closes the ask'
    assert env.ledger.tasks['action_3'].status == TaskStatus.IN_PROGRESS
    assert env.L.get_action_state(_UP, 3) == env.L.ActionState.IN_PROGRESS
    # The round posts the words from the person's seat; the judge takes them
    # as the step's reply.
    env.gc.messages.append({'role': 'user', 'name': 'UserProxy', 'content': words})
    evidence = env.L.recorded_reply_evidence(_UP, 3, env.gc, 0)
    assert evidence and evidence['request_id'] == key, evidence
    message = env.gc.messages[evidence['message_index']]
    assert env.L._user_reply_is_the_evidence(_UP, 3, evidence, message, None) is True


def test_after_a_restart_the_cards_answer_is_taken_once(create_goal):
    env = create_goal
    _park(env)
    _answer()
    # A restart: the session's in-memory task, and any gate flag on it, are new.
    env.cr.user_tasks[_UP] = SimpleNamespace(current_action=3)
    assert _goal_turn(env) == 'the b sound'
    assert _goal_turn(env) == GOAL_PROMPT, 'the answer was taken twice'
    assert env.L.recorded_answers(_UP, 3, 0) == ['the b sound']
