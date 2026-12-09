"""A held step answers its person with its own question, never "Step N is waiting".

LIVE (2026-11-26, installed build #5, speech agent 95568353503): the build
answered its creator 'Step 5 is waiting for your reply' while a step waited
for her, and 'I need your input to finish building this agent. Step 5
("send_message_to_user: Get every flow's saved results, known_words and
syllable_progress from memory.") isn't coming together ...' (16:16:34 and
16:22:47 IST).  REUSE's turn with no request id answered "Step N is waiting
for your reply." the same way (reuse_recipe.py, the #46 branch).

The ONE hold-reply rule (hevolve-66e6 with hartos-17, 2026-11-26; owner: no
machinery text reaches a person), read once in
lifecycle_hooks.held_step_question and answered by held_step_reply at both
sites: the open ask record's 'asked', else the question part of its
'question'; else the newest question the step's window still holds open, a
send that asked or a card with no answer (its own title and description);
with none, the plain line HELD_STEP_FALLBACK_LINE, and no model is asked:
the node's model's line in the person's language failed hartos-17's held-out
run on the 4B (rv_c13, 2026-11-26: English in 8 of 8 child cases whose Tamil
came from the store).  Never empty, no step number, no tool name.  The
creator line keeps its step number (she reviewed the numbered plan) but not
the plan's tool syntax.  The hold itself does not change.

    python -m pytest tests/unit/test_a_held_step_answers_with_its_own_question.py -q -p no:cacheprovider --noconftest
"""
import json
from types import SimpleNamespace

import pytest

pytest.importorskip('autogen', reason='autogen not installed')

from tests.unit.test_completion_needs_real_work import _call, _result  # noqa: E402

STEP = ("send_message_to_user: Get every flow's saved results, known_words and "
        "syllable_progress from memory.")
DRAFT = ("Here is this week's plan: three short sessions with paal and poo. "
         "Shall I start with Monday?")
LINE_TA = 'உங்கள் பதிலுக்காக நான் காத்திருக்கிறேன்.'


# ── tests/conftest.py's fixtures, here so the file runs under --noconftest ──

@pytest.fixture
def test_user_id():
    return 123


@pytest.fixture
def test_prompt_id():
    return 456


@pytest.fixture
def mock_flask_app():
    from flask import Flask
    app = Flask(__name__)
    app.config['TESTING'] = True
    with app.app_context():
        yield app


@pytest.fixture
def sample_config_json(tmp_path, test_prompt_id, monkeypatch):
    prompts = tmp_path / 'prompts'
    prompts.mkdir()
    import hartos.create_recipe as cr
    import hartos.helper as h
    for mod in (cr, h):
        if hasattr(mod, 'PROMPTS_DIR'):
            monkeypatch.setattr(mod, 'PROMPTS_DIR', str(prompts))
    monkeypatch.chdir(tmp_path)
    config = {'personas': [{'name': 'Parent'}],
              'flows': [{'persona': 'Parent', 'actions': [STEP]}]}
    (prompts / f'{test_prompt_id}.json').write_text(json.dumps(config),
                                                     encoding='utf-8')
    return config


def _window(*rounds, action_id=1):
    """The step's window: its dispatch, then each round's messages."""
    log = [{'role': 'user', 'name': 'ChatInstructor',
            'content': f'Execute Action {action_id}: {STEP} ,Latest User message: '}]
    for messages in rounds:
        log += messages
    return log


def _send(call_id, text, expects_reply=None):
    args = {'text': text}
    if expects_reply is not None:
        args['expects_reply'] = expects_reply
    return [_call(call_id, 'send_message_to_user', json.dumps(args)),
            _result(call_id, f'Message sent successfully to user with request_id: '
                             f'msg_{call_id}-intermediate')]


def _card(call_id, ask_id, status, title="Weekly review",
          description="Which day suits you for the weekly review?", answer=None):
    component = {'type': 'form', 'title': title, 'description': description,
                 'fields': [{'name': 'day', 'label': 'Day', 'type': 'text'}]}
    result = {'answered': status == 'answered', 'ask_id': ask_id, 'status': status}
    if status == 'answered':
        result['answer'] = answer
    return [_call(call_id, 'ask_person', json.dumps(
                {'component': json.dumps(component), 'wait_seconds': 60})),
            _result(call_id, json.dumps(result))]


@pytest.fixture
def hooks(monkeypatch):
    """lifecycle_hooks with the step's ask record and window set per test,
    and the node's model recorded instead of called, ready with a line
    (``line``), so a test shows the held step never asks it."""
    import hartos.lifecycle_hooks as lh
    import core.llm_json
    state = SimpleNamespace(record=None, messages=[], asked=[], line=None,
                            stores={'456': {}, '123_456': {}})
    monkeypatch.setattr(lh, 'ledger_open_ask', lambda up, aid, flow: state.record)
    monkeypatch.setattr(lh, 'recorded_answer_requests', lambda up, aid, *a, **k: [])
    monkeypatch.setattr(lh, 'get_registered_groupchat',
                        lambda up: SimpleNamespace(messages=state.messages))

    def model(content, schema, name, **kw):
        state.asked.append((content, name, kw))
        return {'line': state.line} if state.line is not None else None
    monkeypatch.setattr(core.llm_json, 'ask_model_json', model)
    # The saved stores, by store id (the agent's: '456'; this person's:
    # '123_456'; another person's: '999_456'), as the loader get_data_by_key
    # uses reads them; a store not given here reads as the real loader does.
    import hartos.helper
    real_load = hartos.helper.load_agent_data_from_file

    def load(store_id, agent_data):
        if str(store_id) in state.stores:
            agent_data[store_id] = state.stores[str(store_id)]
            return True
        return real_load(store_id, agent_data)
    monkeypatch.setattr(hartos.helper, 'load_agent_data_from_file', load)
    state.lh, state.real_load = lh, real_load
    return state


UP = '123_456'


# ── The chain: one reader ──

def test_the_records_asked_is_the_question(hooks):
    hooks.record = {'asked': 'Shall I start with Monday?', 'question': DRAFT}
    hooks.messages = _window(_send('c1', 'something else entirely?'))
    assert hooks.lh.held_step_question(UP, 1, 0) == 'Shall I start with Monday?'


def test_an_older_record_gives_the_question_part_of_what_it_asked(hooks):
    hooks.record = {'asked': None, 'question': DRAFT}
    assert hooks.lh.held_step_question(UP, 1, 0) == 'Shall I start with Monday?'


def test_with_no_question_on_record_the_windows_open_send_is_the_question(hooks):
    hooks.record = {'asked': None, 'question': None}
    hooks.messages = _window(_send('c1', DRAFT))
    assert hooks.lh.held_step_question(UP, 1, 0) == 'Shall I start with Monday?'


def test_a_card_after_the_send_is_the_question_in_its_own_words(hooks):
    hooks.messages = _window(_send('c1', DRAFT), _card('c2', 'A1', 'waiting_for_person'))
    assert hooks.lh.held_step_question(UP, 1, 0) == (
        'Weekly review: Which day suits you for the weekly review?')


def test_an_answered_card_leaves_no_question_open(hooks):
    hooks.messages = _window(_send('c1', DRAFT),
                             _card('c2', 'A1', 'answered', answer={'day': 'Monday'}))
    assert hooks.lh.held_step_question(UP, 1, 0) == ''


def test_a_card_that_never_reached_the_person_is_no_question(hooks):
    refused = [_call('c2', 'ask_person', json.dumps({'component': json.dumps(
                   {'type': 'form', 'description': 'Which day?'})})),
               _result('c2', json.dumps({'answered': False, 'refused': 'no_agent',
                                         'status': 'refused'}))]
    hooks.messages = _window(refused)
    assert hooks.lh.held_step_question(UP, 1, 0) == ''


# ── With no question anywhere: the plain line, and no model is asked ──

STEP_CHILD = ("send_message_to_user: Ask the child to say amma in home_language "
              "and praise child_name.")


def test_no_question_answers_with_the_plain_line_and_asks_no_model(hooks):
    """hartos-17's ruling on the held-out run of 2026-11-26 (rv_c13): the
    model's line in the person's language failed on the 4B, so with no
    question the held step answers with the floor, even with the child's
    language saved and a model ready with a Tamil line."""
    hooks.stores['123_456'] = {'home_language': 'Tamil', 'child_name': 'Zoey'}
    hooks.line = LINE_TA
    reply = hooks.lh.held_step_reply(UP, 1, 0)
    assert reply == hooks.lh.HELD_STEP_FALLBACK_LINE and reply.strip()
    assert 'Step' not in reply and 'send_message' not in reply, reply
    assert hooks.asked == [], 'the model was asked for the held step line'


def test_a_question_found_asks_the_model_nothing(hooks):
    hooks.record = {'asked': 'Shall I start with Monday?'}
    hooks.line = LINE_TA
    assert hooks.lh.held_step_reply(UP, 1, 0) == 'Shall I start with Monday?'
    assert hooks.asked == []


# ── CREATE: the build's turn on a held step ──

@pytest.fixture
def create_turn(hooks, test_user_id, test_prompt_id, mock_flask_app, sample_config_json,
                monkeypatch):
    """create_recipe._ask_for_help on the person's own turn, over the real
    create_agents seam (test_create_gate_stops_the_chat._built_selector)."""
    from tests.unit.test_create_gate_stops_the_chat import _built_selector
    from hartos.threadlocal import thread_local_data
    import hartos.create_recipe as cr
    thread_local_data.set_request_id('msg_her_turn')
    with _built_selector(test_user_id, test_prompt_id) as built:
        monkeypatch.setattr(cr, 'get_registered_groupchat',
                            lambda up: SimpleNamespace(messages=hooks.messages))
        built.cr, built.hooks = cr, hooks
        yield built


def _held(task, kind):
    task._needs_user_input_action_id, task._needs_user_input_kind = 1, kind


def test_create_answers_a_held_step_with_its_recorded_question(create_turn):
    from core.constants import USER_INPUT_GATE_AWAITING_REPLY
    s = create_turn
    _held(s.task, USER_INPUT_GATE_AWAITING_REPLY)
    s.hooks.record = {'asked': 'Shall I start with Monday?'}
    reply = s.cr._ask_for_help(s.up, 456, 1, STEP, 'the step waits for her')
    assert reply == 'Shall I start with Monday?'
    # The hold is the gate's and stays as it was.
    assert (s.task._needs_user_input_action_id, s.task._needs_user_input_kind) == (
        1, USER_INPUT_GATE_AWAITING_REPLY)


def test_create_answers_with_the_windows_question_when_the_record_has_none(create_turn):
    from core.constants import USER_INPUT_GATE_HUMAN_REQUIRED
    s = create_turn
    # The gate recorded no reply kind, but the step's question is out.
    _held(s.task, USER_INPUT_GATE_HUMAN_REQUIRED)
    s.hooks.record = {'asked': None, 'question': None}
    s.hooks.messages = _window(_send('c1', DRAFT))
    reply = s.cr._ask_for_help(s.up, 456, 1, STEP, 'the step waits for her')
    assert reply == 'Shall I start with Monday?', reply
    assert "isn't coming together" not in reply


def test_create_answers_with_an_open_cards_question_whatever_kind_the_gate_kept(
        create_turn):
    """The step asked on a card, which the gate's kind does not say: its
    question is still the reply, not the creator line."""
    from core.constants import USER_INPUT_GATE_HUMAN_REQUIRED
    s = create_turn
    _held(s.task, USER_INPUT_GATE_HUMAN_REQUIRED)
    s.hooks.messages = _window(_card('c2', 'A1', 'waiting_for_person'))
    reply = s.cr._ask_for_help(s.up, 456, 1, STEP, 'it waits for her card')
    assert reply == 'Weekly review: Which day suits you for the weekly review?', reply


@pytest.mark.parametrize('answered_on', ['card', 'send'])
def test_create_never_answers_with_a_question_already_answered(
        create_turn, monkeypatch, answered_on):
    """hartos-17's condition on _ask_for_help reading held_step_question
    first: an ANSWERED question, on a card or a send, is never the reply (a
    stuck step would ask the creator again what she answered); only an open
    one is."""
    from core.constants import USER_INPUT_GATE_HUMAN_REQUIRED
    s = create_turn
    _held(s.task, USER_INPUT_GATE_HUMAN_REQUIRED)
    if answered_on == 'card':
        s.hooks.messages = _window(_card('c2', 'A1', 'answered', answer={'day': 'Monday'}))
    else:
        s.hooks.messages = _window(_send('c1', DRAFT), [
            {'role': 'user', 'name': 'UserProxy', 'content': 'Monday works'}])
        monkeypatch.setattr(s.hooks.lh, 'recorded_answer_requests',
                            lambda up, aid, *a, **k: [('Monday works', 'msg_her_answer')])
        monkeypatch.setattr(s.cr, 'recorded_answers',
                            lambda up, aid, *a, **k: ['Monday works'])
    reply = s.cr._ask_for_help(s.up, 456, 1, STEP, 'it did not complete')
    assert reply.startswith('I need your input to finish building this agent.'), reply
    assert 'Monday' not in reply and 'Which day' not in reply, reply
    assert s.hooks.asked == [], 'an answered question is no reason to ask the model'


def test_create_after_a_restart_answers_with_the_plain_line_and_asks_no_model(
        create_turn):
    """After a restart the window is empty and the record carries no
    question: the build's real _ask_for_help answers with the floor, even
    with the child's language saved and a model ready with a Tamil line
    (hartos-17's ruling on the held-out run of 2026-11-26)."""
    from core.constants import USER_INPUT_GATE_AWAITING_REPLY
    s = create_turn
    _held(s.task, USER_INPUT_GATE_AWAITING_REPLY)
    s.hooks.messages = []
    s.hooks.stores['123_456'] = {'home_language': 'Tamil'}
    s.hooks.line = LINE_TA
    reply = s.cr._ask_for_help(s.up, 456, 1, STEP_CHILD, 'the step waits for her')
    assert reply == s.hooks.lh.HELD_STEP_FALLBACK_LINE, reply
    assert s.hooks.asked == [], 'the model was asked for the held step line'
    # The hold is the gate's and stays as it was.
    assert (s.task._needs_user_input_action_id, s.task._needs_user_input_kind) == (
        1, USER_INPUT_GATE_AWAITING_REPLY)


def test_the_creator_line_names_the_step_without_the_plans_tool_syntax(create_turn):
    from core.constants import USER_INPUT_GATE_HUMAN_REQUIRED
    s = create_turn
    _held(s.task, USER_INPUT_GATE_HUMAN_REQUIRED)
    reply = s.cr._ask_for_help(s.up, 456, 1, STEP, 'it did not complete')
    assert reply.startswith('I need your input to finish building this agent. Step 1 '), reply
    assert "Get every flow's saved results" in reply, reply
    assert 'send_message_to_user' not in reply and '—' not in reply, reply
    assert s.hooks.asked == [], 'the creator line needs no model'


# ── REUSE: a turn with no request id on a held step (#46) ──

@pytest.fixture
def reuse_gate(hooks, mock_flask_app, monkeypatch):
    import hartos.reuse_recipe as rr
    monkeypatch.setattr(rr, '_reuse_held_action', lambda up: 1)
    monkeypatch.setattr(rr, '_reuse_action_flow', lambda up, aid: 0)
    return rr


def test_reuse_answers_a_held_step_with_its_question(reuse_gate, hooks):
    hooks.record = {'asked': 'Shall I start with Monday?', 'question': DRAFT}
    assert reuse_gate._reuse_held_step_gate(UP, '') == 'Shall I start with Monday?'


def test_reuse_with_no_question_on_record_answers_with_the_plain_line_not_step_n(
        reuse_gate, hooks):
    hooks.record = {'asked': None, 'question': None}
    hooks.stores['123_456'] = {'home_language': 'Tamil'}
    hooks.line = LINE_TA
    reply = reuse_gate._reuse_held_step_gate(UP, '')
    assert reply == hooks.lh.HELD_STEP_FALLBACK_LINE
    assert not reply.startswith('Step'), reply
    assert hooks.asked == [], 'the model was asked for the held step line'


# ── #231: the question went out in the turn being answered ──
#
# LIVE (2026-12-09 01:33 IST, installed build #37, agent 1796757290938, request
# msg_1796760165194_gg7kdj): action 1 sent "Hi! One of my favorite ... What
# about you, what's a small thing that makes your morning feel ...?" in this
# turn, the gate held the step, and the turn's reply was the question part
# alone (held_step_question's asked_part).  It was shown as its own message
# and spoken a second time (TTS sentence 0 of the reply = the send's sentence
# 1, the same clip).  A held turn's reply IS its newest send: the copy the
# clients drop (Nunba chatBubble.repeatsShownMessage, Android ChatBubble.
# shouldDrop) and crossbar_publish.turn_speech_text does not say again.

GREETING = ("Hi! One of my favorite little morning moments is watching the sun "
            "peek over the horizon. What about you, what's a small thing that "
            "makes your morning feel good?")


def _send_in(turn, call_id, text):
    """A send whose receipt names the turn it went out in, as CREATE's
    send_message_to_user1 writes it ('<turn>-intermediate-<n>')."""
    return [_call(call_id, 'send_message_to_user',
                  json.dumps({'text': text, 'expects_reply': True})),
            _result(call_id, f'Message sent successfully to user with request_id: '
                             f'{turn}-intermediate-1796748450243')]


def test_create_answers_a_question_sent_in_this_turn_with_the_send_itself(create_turn):
    from core.constants import USER_INPUT_GATE_AWAITING_REPLY
    s = create_turn
    _held(s.task, USER_INPUT_GATE_AWAITING_REPLY)
    # The hold recorded the ask in this turn, its 'asked' the question part.
    s.hooks.record = {'asked': s.hooks.lh.asked_part(GREETING), 'question': GREETING}
    s.hooks.messages = _window(_send_in('msg_her_turn', 'c1', GREETING))
    reply = s.cr._ask_for_help(s.up, 456, 1, STEP, 'the step waits for her')
    assert reply == GREETING, reply


def test_a_question_sent_in_an_earlier_turn_is_still_its_question_part(create_turn):
    """The rule is the turn's own: a later turn on the held step is reminded
    with the question, not sent the whole message again."""
    from core.constants import USER_INPUT_GATE_AWAITING_REPLY
    s = create_turn
    _held(s.task, USER_INPUT_GATE_AWAITING_REPLY)
    s.hooks.record = {'asked': s.hooks.lh.asked_part(GREETING), 'question': GREETING}
    s.hooks.messages = _window(_send_in('msg_an_earlier_turn', 'c1', GREETING))
    reply = s.cr._ask_for_help(s.up, 456, 1, STEP, 'the step waits for her')
    assert reply == "What about you, what's a small thing that makes your morning feel good?"


def test_the_turns_reply_equal_to_its_spoken_send_is_not_said_again(create_turn):
    """The reply the held turn now gives is the one the speech rule takes
    as already heard: nothing of it is said a second time."""
    from core.constants import USER_INPUT_GATE_AWAITING_REPLY
    from core.peer_link import crossbar_publish as cp
    s = create_turn
    _held(s.task, USER_INPUT_GATE_AWAITING_REPLY)
    s.hooks.record = {'asked': s.hooks.lh.asked_part(GREETING), 'question': GREETING}
    s.hooks.messages = _window(_send_in('msg_her_turn', 'c1', GREETING))
    reply = s.cr._ask_for_help(s.up, 456, 1, STEP, 'the step waits for her')
    # The send as the publisher records it: shown, then spoken as it was
    # sent (_speak_send files it under the turn).
    cp._note_turn_send('msg_her_turn-intermediate-1796748450243', GREETING)
    cp._turn_spoken.setdefault('msg_her_turn', []).append(GREETING)
    assert cp.turn_speech_text('msg_her_turn', reply) == ''
