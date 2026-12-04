"""A background goal's step whose output is a question goes to its PERSON.

The owner's ruling, 31 Oct (relayed by hartos-00): a daemon, hive or timer
goal's step whose output is a question pauses the goal, the owner is sent
the question, and their answer resumes the step: not GAVE_UP-and-retry, not
skip, never "done".

Part B1, the park: GoalManager.escalate_goal takes the question as ``ask``.
From hartos-00's review of the design:
  * Q1: an explicit ask selects the human stage directly; the question is the
    owner's to answer, not the expert model's.  Never a faked
    tried=['expert'].
  * Q3: a node with nobody to tell parks with the existing no-owner cause
    and sends nothing.
  * item 3: the question rides the in-app row only; the push carries the
    goal's scrubbed title, never the question.
From hartos-c9's conditions (2 Nov):
  * the person told is core.event_attribution.person_for(the goal's owner):
    measured on the owner's desktop, 38 of 38 active goals name no owner
    (system_bootstrap) and a goal's REUSE session runs as an agent row, so
    nearly every background question is the node owner's;
  * B2b (2026-12-03): the question is one answerable card
    (person_ask.ask), filed once the hand-off has committed, no longer a
    'goal_needs_help' notice nobody could answer (74 of them on the owner's
    desktop, 44 goals still paused on them); the card, its answer and its
    fallbacks are pinned in test_a_paused_goals_question_is_an_answerable_card;
  * a no-owner park is never silent: a warning names the goal and the cause;
  * a dashboard resume parks again, tells nobody twice, and never ends the
    goal done, skipped or retried.

Real GoalManager, the one hand-off (lifecycle_hooks.hand_goal_to_its_person),
person_ask, NotificationService and in-memory social DB; Firebase is recorded
at core.fcm_sync.send_fcm_push (the harness of
test_central_asks_reach_the_person.py) and the Liquid UI card at
liquid_ui_service.push_agent_ui.

    python -m pytest tests/unit/test_a_daemon_ask_goes_to_the_owner.py -q
"""
from __future__ import annotations

import logging
import os
import sys
import uuid
from types import SimpleNamespace

os.environ['HEVOLVE_DB_PATH'] = ':memory:'

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from integrations.social.models import (  # noqa: E402
    AgentGoal, Notification, User, db_session)
from tests.unit.test_central_asks_reach_the_person import (  # noqa: E402,F401
    _goal, _notifications, _person, _settle, pushes)

_QUESTION = 'Which topic should the next lesson cover, fractions or decimals?'
_EXPERT = SimpleNamespace(model_id='qwen3.8-27b-expert')


@pytest.fixture(autouse=True)
def cards(monkeypatch):
    """The Liquid UI cards put to people (push_agent_ui recorded), and the
    question's chat.new and audit line kept off the live services (the
    recording test_person_ask's legs fixture does)."""
    import integrations.agent_engine.liquid_ui_service as lui
    import security.audit_trail as audit_trail
    from integrations.social import chat_messages
    shown = []
    monkeypatch.setattr(lui, 'push_agent_ui',
                        lambda agent_id, card, user_id=None: shown.append(
                            (user_id, dict(card))) or True)
    monkeypatch.setattr(lui, 'withdraw_agent_ui', lambda msg_id: 0, raising=False)
    monkeypatch.setattr(chat_messages, 'publish_new', lambda row: None)
    monkeypatch.setattr(audit_trail, 'record_conversation_row', lambda row: None)
    from integrations.agent_engine import person_ask
    with person_ask._lock:
        person_ask._asks.clear()
    return shown


def _ask(goal_id, monkeypatch, question=_QUESTION):
    """The daemon turn's ask, handed on the one way CREATE's _ask_for_help
    and REUSE hand a stuck action on (lifecycle_hooks.hand_goal_to_its_person),
    with the question as ``ask``.  An expert IS configured: the question must
    still go to the person.  Returns the stage."""
    from hartos.lifecycle_hooks import hand_goal_to_its_person
    from integrations.agent_engine.goal_manager import GoalManager
    monkeypatch.setattr(GoalManager, '_escalation_expert',
                        staticmethod(lambda goal_type=None: _EXPERT))
    return hand_goal_to_its_person(goal_id, 'u_342', '342', 3,
                                   'Ask the learner which topic comes next',
                                   'the step asked a question', 0, ask=question)


def _card_row(ask_id):
    """(person, type) of the bell row a card is filed under."""
    with db_session(commit=False) as db:
        row = db.query(Notification).filter_by(id=ask_id).first()
        return None if row is None else (row.user_id, row.type)


def _config(goal_id):
    with db_session(commit=False) as db:
        goal = db.query(AgentGoal).filter_by(id=goal_id).first()
        return goal.status, dict(goal.config_json or {})


def _agent(owner_id=None):
    """An agent's user row, the kind a background goal's session runs as."""
    uid = str(uuid.uuid4())
    with db_session() as db:
        db.add(User(id=uid, username=f'agent_{uid[:8]}', display_name='an agent',
                    user_type='agent', owner_id=owner_id, api_token=f'tok-{uid}'))
    return uid


def test_an_ask_goes_to_the_owner_even_with_an_expert_configured(pushes, cards,
                                                                monkeypatch):
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', '10202')
    _person('10202')
    gid = _goal(created_by='system_bootstrap', title='Tutor the learner')
    result = _ask(gid, monkeypatch)
    _settle()
    assert result == 'human', result
    status, cfg = _config(gid)
    assert status == 'paused'
    assert cfg.get('pause_cause') == 'needs_help'
    assert cfg['escalation'].get('ask') == _QUESTION
    assert 'expert' not in cfg['escalation'], cfg['escalation']
    ask_id = cfg['escalation'].get('ask_id')
    assert _card_row(ask_id) == ('10202', 'agent_ask'), 'the owner gets an answerable card'
    assert [c['fields'][0]['label'] for _u, c in cards if c.get('ask_id') == ask_id] == [
        _QUESTION], 'the owner reads the question on the card'
    assert _notifications('10202', gid) == [], 'no unanswerable goal_needs_help notice'
    assert len(pushes) == 1
    _user, title, body, _data = pushes[0]
    assert _QUESTION not in title and _QUESTION not in body, \
        'the question never rides the push'


def test_a_goal_owned_by_an_agent_tells_the_agents_person(pushes, monkeypatch):
    """person_for: an agent's question goes to the agent's owner; an agent
    with no owner (the desktop's agent_27130929014_0) to the node's owner."""
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', '10202')
    _person('10202')
    _person('learner-parent')
    owned = _goal(owner_id=_agent(owner_id='learner-parent'), title='Coach the learner')
    _ask(owned, monkeypatch)
    orphan = _goal(owner_id=_agent(), title='Watch the news')
    _ask(orphan, monkeypatch)
    _settle()
    owned_card = _config(owned)[1]['escalation'].get('ask_id')
    orphan_card = _config(orphan)[1]['escalation'].get('ask_id')
    assert _card_row(owned_card) == ('learner-parent', 'agent_ask')
    assert _card_row(orphan_card) == ('10202', 'agent_ask')


def test_a_node_with_nobody_to_tell_parks_no_owner_and_says_so(pushes, monkeypatch,
                                                              caplog):
    """Central today: HEVOLVE_OWNER_USER_ID names an id with no users row
    there.  The park is never silent (hartos-c9's condition 3)."""
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', '10202-absent')
    gid = _goal(created_by='system_bootstrap', title='Tutor the learner')
    with caplog.at_level(logging.WARNING):
        _ask(gid, monkeypatch)
    _settle()
    status, cfg = _config(gid)
    assert status == 'paused'
    assert cfg.get('pause_cause') == 'no_owner_to_ask'
    assert cfg['escalation'].get('ask') == _QUESTION
    assert 'told_at' not in cfg['escalation']
    assert _notifications('10202-absent', gid) == []
    assert [p for p in pushes if p[3].get('goal_id') == gid] == []
    assert [r for r in caplog.records
            if gid in r.getMessage() and 'no_owner_to_ask' in r.getMessage()
            and r.levelno == logging.WARNING], 'the no-owner park names the goal and cause'


def test_the_same_ask_again_tells_the_owner_once(pushes, cards, monkeypatch):
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', '10202')
    _person('10202')
    gid = _goal(created_by='system_bootstrap', title='Tutor the learner again')
    for _ in range(3):
        assert _ask(gid, monkeypatch) == 'human'
    _settle()
    ask_id = _config(gid)[1]['escalation'].get('ask_id')
    assert [c.get('ask_id') for _u, c in cards] == [ask_id], 'one card'
    assert _notifications('10202', gid) == []
    assert [p[3].get('goal_id') for p in pushes if p[3].get('goal_id') == gid] == [gid]


def test_a_dashboard_resume_parks_again_and_tells_nobody_twice(pushes, cards, monkeypatch):
    """hartos-c9's condition 4.  The goal is resumed from the dashboard while
    its step still waits; its next background turn hands the same question
    on again (REUSE's held-step gate, CREATE's ask for help).  The goal parks
    again, nobody is told twice, and it never ends done, skipped or retried."""
    from integrations.agent_engine.goal_manager import GoalManager
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', '10202')
    _person('10202')
    gid = _goal(created_by='system_bootstrap', title='Tutor after a resume')
    _ask(gid, monkeypatch)
    with db_session() as db:
        assert GoalManager.resume_goal(db, gid, resumed_by='10202').get('success')
    assert _config(gid)[0] == 'active'
    _ask(gid, monkeypatch)
    _settle()
    status, cfg = _config(gid)
    assert status == 'paused'
    assert cfg.get('pause_cause') == 'needs_help'
    # The same open question is the same card (person_ask.ask's own rule).
    assert {c.get('ask_id') for _u, c in cards} == {cfg['escalation'].get('ask_id')}
    assert [p[3].get('goal_id') for p in pushes if p[3].get('goal_id') == gid] == [gid]
    assert _notifications('10202', gid) == []
    assert status not in ('completed', 'archived', 'skipped', 'failed')


def test_a_stuck_action_that_asks_nothing_still_goes_to_the_expert_first(
        pushes, monkeypatch):
    """Unchanged for an action that could not be done (#106d): the expert
    gets it first and the goal stays active."""
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', '10202')
    _person('10202')
    gid = _goal(created_by='system_bootstrap', title='Publish the post')
    result = _ask(gid, monkeypatch, question=None)
    assert result == 'expert', result
    status, cfg = _config(gid)
    assert status == 'active'
    assert cfg['escalation'].get('next') == 'expert'
