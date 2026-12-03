"""A paused goal's question is one answerable card, and its answer resumes
the goal (B2b).

MEASURED on the owner's desktop DB (read-only, 2026-12-03): 74
'goal_needs_help' notices from GoalManager.escalate_goal's ask branch
between 11-10 and 11-28, none answerable (the app has no card for that
type), and 44 goals still paused on them.  The question now goes out as ONE
person_ask card (the agent's chat message, one bell row, one push) once the
hand-off has committed; the answer resumes the goal through resume_goal and
is kept on the escalation for the step's next turn
(lifecycle_hooks.escalation_answer_for); a dismissal leaves it paused; a card
that cannot be shown, or that closes unanswered, rings the old bell instead.

File-backed SQLite (HEVOLVE_DB_PATH below, set before the social models are
imported): SQLite has one writer, so a card filed while the hand-off's pause
is still uncommitted waits 3 s on its row and is not filed.  The real
GoalManager, lifecycle_hooks hand-off, person_ask, NotificationService and
SmartLedger; the boundaries are test_person_ask's recorded legs (Liquid UI
card, Firebase push, WAMP).

    python -m pytest tests/unit/test_a_paused_goals_question_is_an_answerable_card.py -q
"""
from __future__ import annotations

import os
import sys
import tempfile
from unittest.mock import patch

os.environ['HEVOLVE_DB_PATH'] = os.path.join(
    tempfile.mkdtemp(prefix='b2b_card_'), 'hevolve_database.db')

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Resolved here, before test_person_ask (imported below) sets ':memory:'.
from integrations.social import models  # noqa: E402
from integrations.social.models import AgentGoal, Notification, db_session  # noqa: E402

import pytest  # noqa: E402

from tests.unit.test_person_ask import (  # noqa: E402,F401
    _no_open_asks, _row, _settle, legs)

QUESTION = 'Which topic should the next lesson cover, fractions or decimals?'
SESSION = 'agent_b2b_342'


@pytest.fixture
def node(monkeypatch, legs):  # noqa: F811
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', '10202')
    assert models.DB_URL != 'sqlite://', 'this file must run on a file-backed database'
    return legs


@pytest.fixture
def ledger():
    """The goal session's ledger, registered as the loops register theirs."""
    from agent_ledger.core import SmartLedger, add_actions_to_ledger
    from hartos import lifecycle_hooks as L
    led = SmartLedger(agent_id='342', session_id=f'{SESSION}_b2b',
                      ledger_dir=tempfile.mkdtemp(prefix='b2b_ledger_'))
    add_actions_to_ledger(led, [{'action': 'say hello', 'action_id': 1},
                                {'action': 'ask the learner the topic', 'action_id': 3}],
                          flow_id=0)
    L.register_ledger_for_session(SESSION, led)
    yield led
    with L._state_lock:
        L._ledger_registry.pop(SESSION, None)


def _goal(gid, title='Tutor the learner'):
    with db_session() as db:
        db.merge(AgentGoal(id=gid, goal_type='marketing', title=title, description='',
                           config_json={}, status='active',
                           created_by='system_bootstrap'))


def _config(gid):
    with db_session(commit=False) as db:
        goal = db.query(AgentGoal).filter_by(id=gid).first()
        return goal.status, dict(goal.config_json or {})


def _hand_off(gid, question=QUESTION, action_id=3):
    """A background step's question, handed to its goal's person the one way
    CREATE and REUSE both hand it (lifecycle_hooks.hand_goal_to_its_person)."""
    from hartos.lifecycle_hooks import hand_goal_to_its_person
    return hand_goal_to_its_person(gid, SESSION, '342', action_id,
                                   'Ask the learner which topic comes next',
                                   'turn exit: asked its person a question', 0,
                                   ask=question)


def _bells(gid):
    """The old unanswerable notices about one goal."""
    with db_session(commit=False) as db:
        return [n.message for n in db.query(Notification).filter_by(
            type='goal_needs_help', target_id=gid).all()]


def _ask_id(gid):
    return _config(gid)[1]['escalation'].get('ask_id')


def _answered(gid, answer='fractions'):
    """The step's question recorded as asked through the escalation (as the
    loops record it before the hand-off), handed on, and answered."""
    from hartos import lifecycle_hooks as L
    from integrations.agent_engine import person_ask
    assert L.record_ask_delivered(SESSION, 3, f'daemon_{gid}', 0, 0,
                                  via='escalation', question=QUESTION)
    _hand_off(gid)
    ask_id = _ask_id(gid)
    assert person_ask.answer_ask(ask_id, {'answer': answer}, '10202')[1] == 200
    return ask_id


# -- the hand-off puts one answerable card -------------------------------------

def test_a_goals_question_is_one_answerable_card(node):
    _goal('g-card')
    assert _hand_off('g-card') == 'human'
    _settle()
    status, cfg = _config('g-card')
    esc = cfg['escalation']
    assert (status, cfg.get('pause_cause')) == ('paused', 'needs_help')
    assert esc.get('ask_id') and esc.get('asked') == '10202' and esc.get('told_at'), esc
    cards = [c for c in node['cards'] if c[1].get('ask_id') == esc['ask_id']]
    assert len(cards) == 1, node['cards']
    agent, card, to = cards[0]
    assert (agent, to) == ('342', '10202')
    assert card['type'] == 'form'
    assert [f.get('label') for f in card['fields']] == [QUESTION]
    row = _row(esc['ask_id'])
    assert (row['user_id'], row['type'], row['is_read']) == ('10202', 'agent_ask', False)
    assert len(node['pushes']) == 1, node['pushes']
    _user, title, body, data = node['pushes'][0]
    assert QUESTION not in title and QUESTION not in body, 'the question never rides the push'
    assert data['ask_id'] == esc['ask_id'] and data.get('goal_id') == 'g-card'
    assert _bells('g-card') == [], 'no unanswerable bell beside the card'


def test_a_card_that_cannot_be_shown_rings_the_old_bell_once(node, monkeypatch):
    import integrations.agent_engine.liquid_ui_service as lui
    monkeypatch.setattr(lui, 'push_agent_ui', lambda *a, **k: False)
    _goal('g-refused')
    for _ in range(3):
        assert _hand_off('g-refused') == 'human'
    _settle()
    bells = _bells('g-refused')
    assert len(bells) == 1 and QUESTION in bells[0], bells
    assert 'ask_id' not in _config('g-refused')[1]['escalation']


def test_the_same_question_handed_on_three_times_is_one_card(node):
    _goal('g-thrice')
    for _ in range(3):
        assert _hand_off('g-thrice') == 'human'
    _settle()
    ask_id = _ask_id('g-thrice')
    assert [c[1].get('ask_id') for c in node['cards']] == [ask_id]
    assert [p[3].get('ask_id') for p in node['pushes']] == [ask_id]
    assert _bells('g-thrice') == []


def test_a_card_lost_to_a_restart_is_asked_again_on_the_next_hand_off(node):
    from integrations.agent_engine import person_ask
    _goal('g-restart')
    _hand_off('g-restart')
    first = _ask_id('g-restart')
    with person_ask._lock:
        person_ask._asks.clear()          # a restart: this process holds no ask
    assert _hand_off('g-restart') == 'human'
    second = _ask_id('g-restart')
    assert second and second != first
    assert [c[1].get('ask_id') for c in node['cards']] == [first, second]
    assert person_ask.ask_state(first, '10202')['status'] == 'expired'


# -- the answer, a dismissal, a lapse -----------------------------------------

def test_the_answer_resumes_the_goal_through_resume_goal_and_is_kept(node):
    from integrations.agent_engine import person_ask
    from integrations.agent_engine.goal_manager import GoalManager
    _goal('g-answer')
    _hand_off('g-answer')
    ask_id = _ask_id('g-answer')
    with patch.object(GoalManager, 'resume_goal', wraps=GoalManager.resume_goal) as resume:
        body, status = person_ask.answer_ask(ask_id, {'answer': 'fractions'}, '10202')
    assert status == 200, body
    assert [c.kwargs.get('resumed_by') for c in resume.call_args_list] == ['answer:10202']
    status, cfg = _config('g-answer')
    assert status == 'active' and 'escalation' not in cfg, cfg
    last = cfg['last_escalation']
    assert (last.get('ask_id'), last.get('answer'), last.get('action_id')) == (
        ask_id, {'answer': 'fractions'}, 3)


def test_another_persons_answer_is_refused_and_a_dismissal_leaves_it_paused(node):
    from integrations.agent_engine import person_ask
    _goal('g-dismiss')
    _hand_off('g-dismiss')
    ask_id = _ask_id('g-dismiss')
    assert person_ask.answer_ask(ask_id, {'answer': 'decimals'}, '777')[1] == 403
    assert _config('g-dismiss')[0] == 'paused'
    assert person_ask.dismiss_ask(ask_id, '10202')[1] == 200
    _settle()
    status, cfg = _config('g-dismiss')
    assert status == 'paused' and cfg['escalation'].get('ask_id') == ask_id
    assert 'answer' not in cfg['escalation']
    assert _bells('g-dismiss') == []


def test_a_card_left_unanswered_past_its_keep_rings_the_bell(node):
    from integrations.agent_engine import person_ask
    _goal('g-lapse')
    _hand_off('g-lapse')
    ask_id = _ask_id('g-lapse')
    with person_ask._lock:
        person_ask._asks[ask_id].created -= person_ask.OPEN_KEEP_S + 1
    # Any later ask lets the asks kept too long go (person_ask._prune).
    person_ask.ask('777', '342', {'type': 'approval', 'action': 'post',
                                  'description': "Post today's reel?"}, prompt_id='342')
    _settle()
    bells = _bells('g-lapse')
    assert len(bells) == 1 and QUESTION in bells[0], bells
    assert _config('g-lapse')[0] == 'paused'
    assert person_ask.ask_state(ask_id, '10202')['status'] == 'expired'


# -- what the step's next turn reads ------------------------------------------

def test_the_reader_gives_the_cards_answer_to_its_own_step_only(node, ledger):
    from hartos.lifecycle_hooks import CARD_ANSWER_KEY, escalation_answer_for
    _goal('g-read')
    ask_id = _answered('g-read')
    rid = 'daemon_g-read'
    assert escalation_answer_for(SESSION, 3, 0, rid) == {
        'answer': 'fractions', 'request_id': f'{CARD_ANSWER_KEY}{ask_id}'}
    assert escalation_answer_for(SESSION, 3, 0, '1730600000') is None, "a person's turn"
    assert escalation_answer_for(SESSION, 3, 0, 'daemon_g-another') is None, "another goal's turn"
    assert escalation_answer_for(SESSION, 1, 0, rid) is None, 'another step'
    assert escalation_answer_for(SESSION, 3, 1, rid) is None, 'another flow'
    assert escalation_answer_for('agent_b2b_999', 3, 0, rid) is None, 'another session'


def test_an_ask_that_reached_the_person_another_way_takes_no_card_answer(node, ledger):
    from hartos import lifecycle_hooks as L
    from integrations.agent_engine import person_ask
    _goal('g-send')
    assert L.record_ask_delivered(SESSION, 3, 'daemon_g-send', 0, 0, via='send',
                                  question=QUESTION)
    _hand_off('g-send')
    assert person_ask.answer_ask(_ask_id('g-send'), {'answer': 'fractions'}, '10202')[1] == 200
    assert L.escalation_answer_for(SESSION, 3, 0, 'daemon_g-send') is None


def test_a_goal_resumed_without_an_answer_gives_its_step_nothing(node, ledger):
    from hartos import lifecycle_hooks as L
    from integrations.agent_engine.goal_manager import GoalManager
    _goal('g-dash')
    assert L.record_ask_delivered(SESSION, 3, 'daemon_g-dash', 0, 0, via='escalation',
                                  question=QUESTION)
    _hand_off('g-dash')
    with db_session() as db:
        assert GoalManager.resume_goal(db, 'g-dash', resumed_by='10202').get('success')
    assert L.escalation_answer_for(SESSION, 3, 0, 'daemon_g-dash') is None


def test_a_later_question_is_not_answered_by_an_earlier_card(node, ledger):
    from hartos import lifecycle_hooks as L
    _goal('g-later')
    _answered('g-later')
    assert L.record_user_answer(SESSION, 3, 'fractions', 0)      # the step took it
    assert L.record_ask_delivered(SESSION, 3, 'daemon_g-later', 5, 0, via='escalation',
                                  question='And how long should each lesson be?')
    assert L.escalation_answer_for(SESSION, 3, 0, 'daemon_g-later') is None


def test_the_escalations_answer_closes_no_other_card_of_the_goals_turns(node, ledger):
    """Every turn of a goal runs as daemon_<goal id>, so closing the cards
    'asked in that turn' would close the session's other cards with the
    escalation's words."""
    from hartos import lifecycle_hooks as L
    from integrations.agent_engine import person_ask
    _goal('g-other')
    assert L.record_ask_delivered(SESSION, 3, 'daemon_g-other', 0, 0, via='escalation',
                                  question=QUESTION)
    _hand_off('g-other')
    other = person_ask.ask(
        '10202', '342', {'type': 'form', 'description': 'For the lesson plan.',
                         'fields': [{'name': 'answer', 'label': 'Which day suits you?',
                                     'type': 'text'}]},
        prompt_id='342', background=True, asked_for='agent_b2b', asked_in='daemon_g-other')
    assert other['ok'], other
    assert L.record_user_answer(SESSION, 3, 'fractions', 0)
    assert L.ledger_open_ask(SESSION, 3, 0) is None, 'the answer closes the escalation ask'
    assert person_ask.ask_state(other['ask_id'], '10202')['status'] == 'open'


def test_a_background_asks_push_names_its_goal_and_an_own_turns_does_not(node):
    from integrations.agent_engine import person_ask

    def form(label):
        return {'type': 'form', 'description': 'For the lesson plan.',
                'fields': [{'name': 'answer', 'label': label, 'type': 'text'}]}
    background = person_ask.ask('10202', '342', form('Which topic next?'), prompt_id='342',
                                background=True, asked_for='agent_b2b',
                                asked_in='daemon_g-push')
    own = person_ask.ask('10202', '342', form('Which day suits you?'), prompt_id='342',
                         asked_for='10202', asked_in='1730600000')
    _settle()
    data = {p[3].get('ask_id'): p[3] for p in node['pushes']}
    assert data[background['ask_id']].get('goal_id') == 'g-push'
    assert 'goal_id' not in data[own['ask_id']]
