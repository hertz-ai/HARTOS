"""A question is part of the asking agent's chat (design_1125 A, v4).

Owner, 2026-11-23 and 2026-11-25: a question an agent asks is a saved chat
message, answerable later; tonight the tablet still showed separate
Later/Dismiss question cards where the desktop shows them inside the chat.
Before this change a question was a Liquid UI card and a bell row only,
never written into the agent's chat (ConversationEntry); the open-ask cap
counted every open ask, so three questions nothing waited on refused every
later one (live 2026-11-25 19:16:46 IST, "3 own asks already open" during
the speech build); and a typed answer the held step took left the card up
on every surface.

Settled in design_1125 v4 and its amendment (hartos-17):
- ask() saves the question as the asking agent's chat message: msg_id is
  the ask id, the agent's ids are on the row, and its attachment is
  {'kind': 'agent_ask', 'ask_id', 'card'}.  Once per ask id; an ask with no
  agent (no prompt_id) stays a card and a bell row.
- person_ask.is_held(ask_id) is True while a tool call waits on the ask
  (wait_for_answer), while a step of the asking session waits for the
  person on the question it asked in that turn (the REUSE and CREATE hold,
  hartos.lifecycle_hooks), or while a waiting goal's card is the ask.  The
  cap counts only held asks.
- A typed reply goes to /chat as today.  When the held step takes it as its
  answer (lifecycle_hooks.record_user_answer, the one answer writer), the
  card it asked closes on every surface with outcome answered_in_chat, and
  a later press on it gets 409.  A reply the step does not take leaves it
  open.
- A finished build still closes its questions (close_create_run_asks), and
  the chat message is marked closed: build_finished.  Every close names its
  outcome on the ask.answered event and on the saved message.

Real person_ask asks through the real ask_person tool (core.agent_tools
.build_core_tool_closures), NotificationService and the in-memory social DB
(the ``legs`` fixture of test_person_ask), a real JSON ledger with the real
hooks (hartos.lifecycle_hooks), and the real chat store
(integrations.social.chat_messages) with its writes run inline and its
chat.new publish recorded.

    python -m pytest tests/unit/test_a_question_is_part_of_the_chat.py -q
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

os.environ['HEVOLVE_DB_PATH'] = ':memory:'

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from tests.unit.test_person_ask import _no_open_asks, _row, _settle, legs  # noqa: E402,F401
from tests.unit.test_every_reply_and_question_names_its_persona import (  # noqa: E402,F401
    CHILD, PARENT, QUESTION, SOLO, SPEECH, _agent_named, kept)

#: The person's turn the held step asked in, a later turn of theirs that asked
#: a file card, the later turn whose words the step takes as its answer, and
#: the child's session with the speech agent.
TURN, CARD_TURN, ANSWERING = 'req-turn-1', 'req-turn-2', 'req-turn-3'
UP = f'{CHILD}_{SPEECH}'
APPROVAL = {'type': 'approval', 'action': 'start_the_lesson',
            'description': 'Shall we start the lesson now?'}


@pytest.fixture
def chat(monkeypatch):
    """The agent chat store, its writes run at once and chat.new recorded."""
    from integrations.social import chat_messages as cm
    published = []
    monkeypatch.setattr(cm, '_EXECUTOR', SimpleNamespace(submit=lambda fn: fn()))
    monkeypatch.setattr(cm, 'publish_new', lambda row: published.append(row))
    return published


@pytest.fixture
def asks(kept, legs, chat):
    _agent_named(SPEECH, 'Speech Buddy')
    legs['published'] = chat
    return legs


@pytest.fixture
def held_step(tmp_path):
    """The child's session: action 1 asked the child in turn TURN and waits
    for the reply (mark_action_waiting_for_user, the one hold CREATE and
    REUSE both write)."""
    from agent_ledger.core import SmartLedger, TaskStatus, add_actions_to_ledger
    from hartos import lifecycle_hooks as L
    L.clear_action_states(UP)
    ledger = SmartLedger(agent_id=SPEECH, session_id=f'{UP}_1',
                         ledger_dir=str(tmp_path / 'ledger'))
    add_actions_to_ledger(ledger, [
        {'action': 'ask what the family calls the child at home', 'action_id': 1},
    ], flow_id=0)
    L.register_ledger_for_session(UP, ledger)
    ledger.tasks['action_1'].status = TaskStatus.IN_PROGRESS
    L.safe_set_state(UP, 1, L.ActionState.IN_PROGRESS, 'working')
    assert L.mark_action_waiting_for_user(UP, 1, 'asks the name at home', flow=0,
                                          asked_in=TURN)
    yield L
    L.clear_action_states(UP)
    with L._state_lock:
        L._ledger_registry.pop(UP, None)


def _tool(session_user=CHILD, request_id=TURN, agent=SPEECH, turn='daemon'):
    """The ask_person tool of one session with ``agent`` (the speech agent),
    as the create loop builds it, each call run from a background goal's turn
    (core.llm_outbound_logger.request_id_context), so its card still goes out.
    A question asked in the person's own running turn goes in the chat and
    never becomes a card (#295 F6; in a build too since owner 2026-12-01 12:10
    IST "all questions shd be part of conversation itself").  Until
    2026-12-01 these calls were wrapped in a build marker that had done
    nothing since 291cad361 read the running turn's id: no turn was bound.
    ``request_id`` is the session's latest /chat id.  ``turn`` is the bound
    turn: 'daemon' a background goal's, a person's request id that person's
    own turn (only a file request keeps its card there), None no turn at all
    (a timed run on the person's session, reuse_recipe.time_based_execution)."""
    from core.agent_tools import build_core_tool_closures
    from core.llm_outbound_logger import request_id_context
    user_prompt = f'{session_user}_{agent}'
    ctx = {'user_id': session_user, 'prompt_id': agent, 'agent_data': {},
           'helper_fun': MagicMock(), 'user_prompt': user_prompt,
           'request_id_list': {user_prompt: request_id}, 'recent_file_id': None,
           'scheduler': None, 'send_message_to_user1': lambda *a, **k: None,
           'retrieve_json': json.loads, 'strip_json_values': lambda d: d,
           'save_conversation_db': lambda *a, **k: None}
    ask_person = {t[0]: t[2] for t in build_core_tool_closures(ctx)}['ask_person']

    def on_its_turn(*args, **kwargs):
        # What the model reads: a refused ask raises ToolRefused with its
        # reply word for word (design d2; tests/unit/tool_reply).
        from tests.unit.tool_reply import reply_of
        if turn is None:
            return reply_of(ask_person, *args, **kwargs)
        with request_id_context(f'daemon_goal-{agent}' if turn == 'daemon' else turn):
            return reply_of(ask_person, *args, **kwargs)
    return on_its_turn


def _ask(component=None, request_id=TURN):
    """The agent asks on the child's session; the tool's reply."""
    return json.loads(_tool(CHILD, request_id)(json.dumps(component or QUESTION), 0))


def _saved(ask_id):
    """The chat rows saved under ``ask_id``."""
    from integrations.social.models import ConversationEntry, db_session
    with db_session(commit=False) as db:
        return [r.to_dict() for r in db.query(ConversationEntry).filter_by(msg_id=ask_id).all()]


def _agent_ask(row):
    [kept_ask] = [a for a in (row.get('attachments') or []) if a.get('kind') == 'agent_ask']
    return kept_ask


def _outcomes(legs, ask_id):
    """The outcome each ask.answered event for ``ask_id`` named."""
    return [d.get('outcome') for t, d, _u in legs['events']
            if t == 'chat.social' and d.get('type') == 'ask.answered'
            and d.get('ask_id') == ask_id]


# -- the question is the asking agent's chat message --------------------------

def test_a_question_is_saved_once_as_the_asking_agents_chat_message(asks):
    ask_id = _ask()['ask_id']
    [row] = _saved(ask_id)
    assert (row['role'], str(row['user_id']), str(row['prompt_id']), str(row['agent_id'])) == (
        'assistant', CHILD, SPEECH, SPEECH)
    assert row['content'] == 'Agent Speech Buddy asks you'
    kept_ask = _agent_ask(row)
    assert kept_ask['ask_id'] == ask_id and kept_ask['card']['ask_id'] == ask_id
    assert [r['msg_id'] for r in asks['published']] == [ask_id]      # chat.new, once
    assert _ask()['ask_id'] == ask_id                                 # the same question again
    assert len(_saved(ask_id)) == 1 and len(asks['published']) == 1


def test_a_question_with_no_agent_stays_a_card_and_a_bell_row(asks):
    from integrations.agent_engine import person_ask
    out = person_ask.ask(CHILD, 'post_to_channel', {
        'type': 'form', 'title': 'Where should posts on Telegram go?',
        'description': 'Your agent is ready to post on Telegram.',
        'fields': [{'name': 'chat_id', 'label': 'Telegram group or channel?', 'type': 'text'}]})
    assert out['ok'] is True, out
    assert _saved(out['ask_id']) == [] and asks['published'] == []


# -- what holds a question, and the cap ----------------------------------------

def test_a_question_is_held_while_a_tool_call_waits_on_it(asks):
    from integrations.agent_engine import person_ask
    ask_id = _ask(request_id='req-other')['ask_id']         # no step waits on this turn
    assert person_ask.is_held(ask_id) is False
    waiter = threading.Thread(target=person_ask.wait_for_answer, args=(ask_id, 10))
    waiter.start()
    deadline = time.monotonic() + 5
    while not person_ask.is_held(ask_id) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert person_ask.is_held(ask_id) is True
    assert person_ask.answer_ask(ask_id, {'home_name': 'Chinnu'}, CHILD)[1] == 200
    waiter.join(5)
    assert person_ask.is_held(ask_id) is False


def test_a_step_waiting_on_its_question_holds_the_card_it_asked(asks, held_step):
    from integrations.agent_engine import person_ask
    held = _ask()['ask_id']                                   # asked in the step's turn
    other = _ask(dict(QUESTION, description='Another turn: the name at home.'),
                 request_id='req-turn-0')['ask_id']
    assert person_ask.is_held(held) is True
    assert person_ask.is_held(other) is False


def test_a_goal_waiting_on_its_card_holds_the_question(asks, tmp_path, monkeypatch):
    """The third hold: a goal waiting for its person, whose staged plan's
    card is this ask (the readers release_holds_answered uses)."""
    import core.platform_paths as platform_paths
    from integrations.agent_engine import dispatch, person_ask
    plan_pid = dispatch.prompt_id_for_goal('g-plan')
    out = person_ask.ask(CHILD, plan_pid, dict(APPROVAL, action=f'approve_plan:{plan_pid}'),
                         prompt_id=plan_pid)
    assert out['ok'] is True, out
    prompts = tmp_path / 'plans'
    prompts.mkdir()
    (prompts / f'{plan_pid}.proposed.json').write_text(json.dumps(
        {'hold': {'ask_id': out['ask_id'], 'asked': CHILD}}), encoding='utf-8')
    monkeypatch.setattr(platform_paths, 'get_recipe_prompts_dir', lambda: str(prompts))
    waiting = []
    monkeypatch.setattr(dispatch, '_get_distributed_coordinator', lambda create=False:
                        SimpleNamespace(goals_waiting_for_a_person=lambda: list(waiting)))
    assert person_ask.is_held(out['ask_id']) is False
    waiting.append('g-plan')
    assert person_ask.is_held(out['ask_id']) is True


def test_questions_nothing_waits_on_no_longer_refuse_the_next(asks):
    """Live 2026-11-25 19:16:46 IST: '3 own asks already open' refused the
    speech build's next question, and nothing waited on the three."""
    from integrations.agent_engine import person_ask
    for n in range(person_ask.MAX_OPEN_PER_PERSON):
        assert _ask(dict(QUESTION, description=f'Question {n}: the name at home.'),
                    request_id='req-other').get('ask_id')
    nxt = _ask(dict(QUESTION, description='One more: the name at home.'),
               request_id='req-other')
    assert nxt.get('status') != 'refused', nxt


def test_questions_a_held_step_waits_on_still_fill_the_cap(asks, held_step):
    from integrations.agent_engine import person_ask
    for n in range(person_ask.MAX_OPEN_PER_PERSON):
        assert _ask(dict(QUESTION, description=f'Question {n}: the name at home.')).get('ask_id')
    nxt = _ask(dict(QUESTION, description='One more: the name at home.'))
    assert (nxt.get('status'), nxt.get('refused')) == ('refused', 'too_many_open_asks'), nxt


# -- a typed reply the held step takes closes its question (v4 N2) -------------

def test_the_reply_the_held_step_takes_closes_its_question_everywhere(asks, held_step):
    """The person types the answer in the chat; the held step takes it
    (record_user_answer, the one answer writer); the card it asked closes on
    every surface with outcome answered_in_chat, and a later press gets 409.
    The conversation's card from another turn that nothing waits on ends
    'expired' (owner 2026-12-18; until then it stayed open, design_1125 v4
    N2); another agent's card stays open."""
    from core.llm_outbound_logger import request_id_context
    from integrations.agent_engine import person_ask
    ask_id = _ask()['ask_id']
    # Not the step's: the same session's card from another turn, and another
    # agent's card from the same turn.
    other_turn = _ask(dict(QUESTION, description='Another turn: the name at home.'),
                      request_id='req-turn-0')['ask_id']
    other_agent = json.loads(_tool(agent=SOLO)(json.dumps(QUESTION), 0))['ask_id']
    with request_id_context(ANSWERING):
        assert held_step.record_user_answer(UP, 1, 'We call her Chinnu', 0)
    _settle()
    assert person_ask.ask_state(ask_id, CHILD)['status'] == 'answered'
    assert person_ask.is_held(ask_id) is False
    assert _outcomes(asks, ask_id) == ['answered_in_chat']
    assert _row(ask_id)['is_read'] is True
    assert _agent_ask(_saved(ask_id)[0])['outcome'] == 'answered_in_chat'
    assert person_ask.answer_ask(ask_id, {'home_name': 'Chinnu'}, CHILD)[1] == 409
    assert person_ask.ask_state(other_turn, CHILD)['status'] == 'expired'
    assert _outcomes(asks, other_turn) == ['expired']
    assert person_ask.ask_state(other_agent, CHILD)['status'] == 'open'
    assert _outcomes(asks, other_agent) == []


def test_an_approval_answered_by_typing_yes_closes_and_a_later_press_gets_409(asks, held_step):
    """v4 amendment: the step's judgment closes the ask, not the card's type."""
    from integrations.agent_engine import person_ask
    ask_id = _ask(APPROVAL)['ask_id']
    assert held_step.record_user_answer(UP, 1, 'yes', 0)
    _settle()
    assert _outcomes(asks, ask_id) == ['answered_in_chat']
    body, status = person_ask.answer_ask(ask_id, {'decision': 'approve'}, CHILD)
    assert status == 409, body


def test_a_reply_the_step_does_not_take_leaves_its_question_open(asks, held_step):
    """The step judged the reply was not its answer ('what do you mean?'):
    nothing is recorded, it holds again, and the question stays open."""
    from integrations.agent_engine import person_ask
    ask_id = _ask()['ask_id']
    assert person_ask.ask_state(ask_id, CHILD)['status'] == 'open'
    assert person_ask.is_held(ask_id) is True
    assert _outcomes(asks, ask_id) == []


# -- a conversation's stale cards end once the person answers in the chat -------
#
# Owner 2026-12-18 ~21:00 IST: "look at the stupid question with choose file
# speech agent has asked in desktop floating window".  Live that day four
# 'choose file' cards stayed up for hours: each was asked on one of the
# person's own turns, nothing waited on it, and the answers given later in the
# chat closed only the cards of the turn the answered step had asked in
# (close_asked_in keyed on that turn alone).  Now, once a step takes the
# person's answer in the chat, typed or spoken, every card of their
# conversation with that agent from another turn that nothing waits on
# (is_held) ends 'expired': the agent reads "ask again if still needed".

def _files(description):
    """A file request: the one card a person's own turn keeps (a file needs a
    picker), the shape of the live 'choose file' cards."""
    return {'type': 'file_request', 'purpose': 'chat_attachment', 'description': description}


def _own_turn_card(turn, description='Send me a picture of the toy.'):
    """The speech agent asks the child for a file on the child's own turn ``turn``
    (the session's latest id is that turn); the card's ask id."""
    out = json.loads(_tool(CHILD, turn, turn=turn)(json.dumps(_files(description)), 0))
    assert out.get('ask_id'), out
    return out['ask_id']


def _hold_another_step(held_step, asked_in):
    """Action 2 of the child's session asked in turn ``asked_in`` and waits
    for the child, as the held_step fixture's action 1 does."""
    from agent_ledger.core import TaskStatus, add_actions_to_ledger
    L = held_step
    ledger = L._ledger_registry[UP]
    add_actions_to_ledger(ledger, [{'action': 'ask for a picture of the toy', 'action_id': 2}],
                          flow_id=0)
    ledger.tasks['action_2'].status = TaskStatus.IN_PROGRESS
    L.safe_set_state(UP, 2, L.ActionState.IN_PROGRESS, 'working')
    assert L.mark_action_waiting_for_user(UP, 2, 'asks for a picture', flow=0,
                                          asked_in=asked_in)


def _answer_in(held_step, turn, answer='Chinnu', **kw):
    """The held step takes the child's answer in the chat in turn ``turn``."""
    from core.llm_outbound_logger import request_id_context
    with request_id_context(turn):
        assert held_step.record_user_answer(UP, 1, answer, 0, **kw)
    _settle()


def test_a_card_from_another_turn_ends_when_the_person_answers_in_the_chat(asks, held_step):
    """The live case: a file card from the child's turn 2 nothing waits on;
    the step asked in turn 1 takes the answer in the chat in turn 3.  The card ends on every
    surface as expired, the agent reads 'expired' (ask again if still
    needed), and a late press is told 410."""
    from integrations.agent_engine import person_ask
    stale = _own_turn_card(CARD_TURN)
    assert person_ask.is_held(stale) is False
    _answer_in(held_step, ANSWERING)
    assert person_ask.ask_state(stale, CHILD)['status'] == 'expired'
    assert person_ask.is_held(stale) is False
    assert _outcomes(asks, stale) == ['expired']
    assert _row(stale)['is_read'] is True
    assert _agent_ask(_saved(stale)[0])['outcome'] == 'expired'
    assert person_ask.answer_ask(stale, {'files': ['x1']}, CHILD)[1] == 410


def test_a_card_asked_in_the_answering_turn_stays_open(asks, held_step):
    from integrations.agent_engine import person_ask
    fresh = _own_turn_card(ANSWERING)
    _answer_in(held_step, ANSWERING)
    assert person_ask.ask_state(fresh, CHILD)['status'] == 'open'
    assert _outcomes(asks, fresh) == []


def test_a_card_answer_recorded_as_the_steps_answer_closes_no_other_card(asks, held_step):
    """A card answer (create_recipe's record_card_answers: request id
    'ask:<id>', lifecycle_hooks.CARD_ANSWER_KEY) is not the person's words in
    the chat: no other card of theirs ends with it (review F1)."""
    from hartos.lifecycle_hooks import CARD_ANSWER_KEY
    from integrations.agent_engine import person_ask
    other = _own_turn_card(CARD_TURN)
    _answer_in(held_step, ANSWERING, answer='{"files": ["x1"]}',
               request_id=f'{CARD_ANSWER_KEY}abc')
    assert person_ask.ask_state(other, CHILD)['status'] == 'open'
    assert _outcomes(asks, other) == []


def test_a_card_another_step_still_waits_on_stays_open(asks, held_step):
    """Action 2 asked in the child's turn 2 and waits for the child: its card of turn 2
    is held (is_held), so an answer recorded for action 1 leaves it up
    (review F3)."""
    from integrations.agent_engine import person_ask
    held = _own_turn_card(CARD_TURN)
    _hold_another_step(held_step, CARD_TURN)
    assert person_ask.is_held(held) is True
    _answer_in(held_step, ANSWERING)
    assert person_ask.ask_state(held, CHILD)['status'] == 'open'
    assert _outcomes(asks, held) == []


def test_a_timed_runs_card_nothing_waits_on_ends_too(asks, held_step):
    """A timed run on the child's session asks with no turn bound (reuse_recipe.
    time_based_execution); its card nothing waits on is the conversation's
    card from another turn, so it ends as well (review F2, option i)."""
    from integrations.agent_engine import person_ask
    timed = json.loads(_tool(CHILD, 'req-turn-0', turn=None)(json.dumps(QUESTION), 0))['ask_id']
    _answer_in(held_step, ANSWERING)
    assert person_ask.ask_state(timed, CHILD)['status'] == 'expired'
    assert _outcomes(asks, timed) == ['expired']


def test_cards_outside_the_persons_conversation_with_this_agent_stay_open(asks, held_step):
    """A background goal's card, another agent's, another person's, and a
    build's card while the build runs: none is the person's conversation's
    card with this agent outside a build, so none ends with their answer."""
    from integrations.agent_engine import person_ask
    background = _ask(dict(QUESTION, description='A goal asks: the name at home.'),
                      request_id='daemon_goal-x')['ask_id']
    other_agent = json.loads(_tool(agent=SOLO, request_id='req-turn-0')(
        json.dumps(QUESTION), 0))['ask_id']
    other_person = json.loads(_tool(session_user=PARENT, request_id='req-turn-0')(
        json.dumps(QUESTION), 0))['ask_id']
    built = []

    @person_ask.create_run
    def recipe(user_id, prompt_id):
        built.append(_own_turn_card(CARD_TURN, 'A build asks for the clips.'))
        return 'still building'

    recipe(CHILD, SPEECH)
    _answer_in(held_step, ANSWERING)
    for still_open, person in ((background, CHILD), (other_agent, CHILD),
                               (other_person, PARENT), (built[0], CHILD)):
        assert person_ask.ask_state(still_open, person)['status'] == 'open', still_open
        assert _outcomes(asks, still_open) == []


def test_a_put_off_card_that_ends_is_not_sent_again(asks, held_step, monkeypatch):
    """Later on the child's stale card, then their answer ends it: when the Later is
    over nothing is sent again (person_ask._later_over)."""
    from integrations.agent_engine import person_ask
    timers, sent_again = [], []
    monkeypatch.setattr(person_ask, '_after', lambda seconds, fn: timers.append(fn))
    monkeypatch.setattr(person_ask, '_send_again', lambda a: sent_again.append(a.ask_id))
    stale = _own_turn_card(CARD_TURN)
    assert person_ask.later_ask(stale, CHILD)[1] == 200
    _answer_in(held_step, ANSWERING)
    for fn in timers:
        fn()
    assert sent_again == []
    assert person_ask.ask_state(stale, CHILD)['status'] == 'expired'


def test_a_kept_answers_own_turn_keeps_its_card(asks, held_step):
    """CREATE's gate records an answer kept from turn ``sent_in`` under the
    request that saved it: the cards of both turns are the answer's own
    (review F7); a card of any other turn ends."""
    from integrations.agent_engine import person_ask
    kept_turn = _own_turn_card(CARD_TURN)
    other = _own_turn_card('req-turn-0', 'Send me a picture of the ball.')
    _answer_in(held_step, ANSWERING, request_id='req-turn-4', sent_in=CARD_TURN)
    assert person_ask.ask_state(kept_turn, CHILD)['status'] == 'open'
    assert person_ask.ask_state(other, CHILD)['status'] == 'expired'


# -- every close names its outcome; a finished build closes its questions ------

def test_every_way_a_question_ends_names_its_outcome(asks):
    from integrations.agent_engine import person_ask
    answered = _ask(dict(QUESTION, description='First: the name at home.'))['ask_id']
    dismissed = _ask(dict(QUESTION, description='Second: the name at home.'))['ask_id']
    assert person_ask.answer_ask(answered, {'home_name': 'Chinnu'}, CHILD)[1] == 200
    assert person_ask.dismiss_ask(dismissed, CHILD)[1] == 200
    _settle()
    assert _outcomes(asks, answered) == ['answered']
    assert _outcomes(asks, dismissed) == ['dismissed']
    assert _agent_ask(_saved(answered)[0])['outcome'] == 'answered'
    assert _agent_ask(_saved(dismissed)[0])['outcome'] == 'dismissed'


def test_a_finished_build_marks_its_question_closed_in_the_chat(asks):
    """M2: a build question answered after the build ends would land out of
    context, so the build's close stays, and the chat message says so."""
    from integrations.agent_engine import person_ask
    asked = []

    @person_ask.create_run
    def recipe(user_id, prompt_id):
        asked.append(_ask()['ask_id'])
        return person_ask.AGENT_BUILT[0]

    assert recipe(CHILD, SPEECH) == person_ask.AGENT_BUILT[0]
    _settle()
    [ask_id] = asked
    assert person_ask.ask_state(ask_id, CHILD)['status'] == 'expired'
    assert _outcomes(asks, ask_id) == ['build_finished']
    assert _agent_ask(_saved(ask_id)[0])['outcome'] == 'build_finished'
