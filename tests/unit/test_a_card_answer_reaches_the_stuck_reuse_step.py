"""The answer on a paused goal's card reaches the REUSE step that asked, once
(B2b, step 5A).

A goal's REUSE session runs as an agent row, so its step's question reaches
nobody in the chat: the step is held, the goal parked and its person given a
card (test_a_paused_goals_question_is_an_answerable_card).  Their answer
resumes the goal; the goal's next turn (daemon_<goal id>, never a person's
request) must take that answer as the step's reply: the held-step gate
resumes the step, the seed carries the answer under the card's request
('ask:<ask id>'), the reply is the step's receipt and the verifier records
it, and the question is not handed on again.  Without it the resumed turn
asked again and filed a new card (a loop), or completed the step on the
model's own words while the old answer stayed on offer.

hartos-84 ruling 08:20Z: the four places REUSE asks "may this turn carry the
person's reply" read ONE helper (_reuse_turn_carries_a_reply): a person's own
turn, or a card's answer captured for THIS step; a plain goal turn is
unchanged.

Driven through the real chat_agent, ledger, hand-off, GoalManager and
person_ask (test_reuse_reply_is_evidence's speech harness, test_person_ask's
recorded legs), with only the model seats scripted.

    python -m pytest tests/unit/test_a_card_answer_reaches_the_stuck_reuse_step.py -q
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from tests.unit.test_person_ask import _no_open_asks, _settle, legs  # noqa: F401
from tests.unit.test_reuse_reply_is_evidence import ASK_LINE, _task, speech  # noqa: F401

GID = 'b2b-reuse-goal'
DAEMON = f'daemon_{GID}'


def _goal():
    from integrations.social.models import AgentGoal, db_session
    with db_session() as db:
        db.merge(AgentGoal(id=GID, goal_type='marketing', title='Coach Arjun',
                           description='', config_json={}, status='active',
                           created_by='system_bootstrap'))


def _config():
    from integrations.social.models import AgentGoal, db_session
    with db_session(commit=False) as db:
        goal = db.query(AgentGoal).filter_by(id=GID).first()
        return goal.status, dict(goal.config_json or {})


@pytest.fixture
def goal_turns(speech, legs, monkeypatch):  # noqa: F811
    """A goal's first REUSE turn: its ask step sends the question on the
    goal's own turn, so the step holds and the goal's person gets a card."""
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', '10202')

    def build(**kw):
        _goal()
        run = speech(ask_verdict='pending', **kw)
        run.turn('tick', DAEMON)
        _settle()
        status, cfg = _config()
        assert status == 'paused', (status, cfg)
        run.ask_id = cfg.get('escalation', {}).get('ask_id')
        assert run.ask_id, cfg
        run.legs = legs
        return run
    return build


def _answer(run, words='ba'):
    from integrations.agent_engine import person_ask
    body, status = person_ask.answer_ask(run.ask_id, {'answer': words}, '10202')
    assert status == 200, body
    assert _config()[0] == 'active'


def test_the_resumed_goal_turn_takes_the_cards_answer_as_the_steps_reply(goal_turns):
    run = goal_turns()
    _answer(run)
    steers_before = len(run.state['steers'])
    with patch.object(run.L, '_promote_verified_outcome') as promote, \
            patch.object(run.rr, 'hand_goal_to_its_person',
                         wraps=run.rr.hand_goal_to_its_person) as handed:
        run.turn('tick', DAEMON, kind='reply')
    assert handed.call_count == 0, 'the answered question was handed on again'
    assert run.state['sends'] == [ASK_LINE], 'the question was asked again'
    assert run.rr.user_tasks[run.key].current_action == 4
    assert bool(run.L.recorded_answer_requests(run.key, 1, 0)) is True
    assert _task(run, 1).result == 'ba', _task(run, 1).result
    assert run.L.ledger_open_ask(run.key, 1, 0) is None
    seed = next(s for s in run.state['steers'][steers_before:]
                if s.startswith(f'{run.rr._REUSE_ACTION_MESSAGE_PREFIX}1:'))
    assert run.rr._REUSE_REPLY_PREFACE in seed and 'ba' in seed, seed
    assert 1 not in [c.args[1] for c in promote.call_args_list], (
        "the person's answer is never promoted as the agent's output")
    assert len(run.legs['cards']) == 1


def test_the_cards_answer_is_taken_once(goal_turns):
    run = goal_turns()
    _answer(run)
    run.turn('tick', DAEMON, kind='reply')
    answers = [e.get('answer') for e in
               _task(run, 1).context.get(run.L.USER_INPUT_EVIDENCE_KEY) or []]
    assert answers == ['ba'], answers
    assert run.L.escalation_answer_for(run.key, 1, 0, DAEMON) is None


def test_a_goal_resumed_without_an_answer_holds_its_step_as_before(goal_turns):
    """The plain goal turn (no card answer) is unchanged: the step neither
    runs nor asks again, the goal parks again on the card still open."""
    from agent_ledger.core import TaskStatus
    from core.agent_tools import is_waiting_for_person
    from integrations.agent_engine.goal_manager import GoalManager
    from integrations.social.models import db_session
    run = goal_turns()
    with db_session() as db:
        assert GoalManager.resume_goal(db, GID, resumed_by='10202').get('success')
    dispatched, sends = list(run.state['dispatched']), list(run.state['sends'])
    reply = run.turn('tick', DAEMON, kind='reply')
    _settle()
    assert is_waiting_for_person(reply), reply
    assert run.state['dispatched'] == dispatched and run.state['sends'] == sends
    assert _task(run, 1).status == TaskStatus.BLOCKED
    status, cfg = _config()
    assert status == 'paused' and cfg['escalation'].get('ask_id') == run.ask_id
    assert len(run.legs['cards']) == 1, 'no second card for the open question'


def test_only_a_card_answer_for_this_step_lets_a_goal_turn_take_a_reply(speech):  # noqa: F811
    """The fold (hartos-84 ruling 08:20Z): the four places read one helper.
    A plain goal turn takes no reply, nor does a stray captured reply that is
    no card's, nor a later step of the same turn; a person's own turn does,
    as before."""
    from core.llm_outbound_logger import request_id_context
    from hartos.lifecycle_hooks import CARD_ANSWER_KEY
    run = speech()
    carries = run.rr._reuse_turn_carries_a_reply
    pending = run.rr._reuse_pending_reply
    with request_id_context(DAEMON):
        pending.pop(run.key, None)
        assert carries(run.key, 1) is False
        pending[run.key] = {'action_id': 1, 'request_id': 'request-2', 'reply': 'ba'}
        assert carries(run.key, 1) is False
        assert carries(run.key, 1, card_only=True) is False
        pending[run.key] = {'action_id': 1, 'request_id': f'{CARD_ANSWER_KEY}c1',
                            'reply': 'ba'}
        assert carries(run.key, 1) is True
        assert carries(run.key, 1, card_only=True) is True
        assert carries(run.key, 2) is False
    with request_id_context('request-2'):
        pending.pop(run.key, None)
        assert carries(run.key, 1) is True
        assert carries(run.key, 1, card_only=True) is False


def test_a_card_answer_with_no_receipt_ends_the_step_and_is_not_offered_again(goal_turns):
    """The no-receipt fallback (reuse_recipe _advance_reuse_action, the
    branch after _reuse_completion_evidence) stays a person's-turn hold: a
    hold there would keep the escalation's ask open with the answer captured,
    so every later goal tick would resume the step and offer the same answer
    again, with no re-steer bound.  The step gives up instead, its ask is
    abandoned, and the answer is not offered again."""
    def lose_the_seed(state, aid, content):
        # The group log no longer holds the seed the answer rode in (a
        # trimmed log), so no receipt can point at it.
        if aid == 1 and state['turn'] == 'reply':
            pending = run.rr._reuse_pending_reply.get(run.key)
            if pending:
                pending['seed_text'] = 'a seed this log no longer holds'
        return None
    run = goal_turns(assistant_script=lose_the_seed)
    _answer(run)
    run.turn('tick', DAEMON, kind='reply')
    _settle()
    assert bool(run.L.recorded_answer_requests(run.key, 1, 0)) is False
    assert run.L.ledger_open_ask(run.key, 1, 0) is None, 'the given-up step keeps no ask'
    assert run.L.escalation_answer_for(run.key, 1, 0, DAEMON) is None
    assert len(run.legs['cards']) == 1
