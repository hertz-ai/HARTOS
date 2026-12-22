"""A turn whose model chose silence answers /chat with the kept shape.

The agent may stay silent on an open-mic final that was not for it (owner,
15 Dec 2026; reviewed design rv_silent, hartos-c9).  On the wire that turn
is typed exactly as a message kept for a running turn is: no words, `kept`
true, its own `reason`.  Every reader of /chat already shows and says nothing
for `kept` (integrations.channels.chat_contract.chat_turn_kept; Nunba's
/chat passes the mark on and skips its raw-model fallback), so no reader
changes.

  * One writer of the kept body (R4), two reasons.
  * The open-mic fact rides the thread for the turn only (R6): set on every
    /chat, False included, and gone when the request ends.
  * A replay of kept messages carries open_mic only when EVERY kept message
    was an open-mic final (R5).

Driven through the REAL /chat (app.test_client), on the REUSE ladder, with
the fixture pattern of test_chat_attachments_reach_turn.py.  The turn itself
is a stand-in that does what a reuse turn does with the real mark and the
real tool (hartos.helper, core.agent_tools.stay_silent); the real turn loop
is driven in test_the_agent_may_stay_silent_on_speech_not_for_it.py.  No
network (tests.conftest.refuse_all_network), prompts under tmp_path.

    python -m pytest tests/unit/test_a_silent_open_mic_turn_is_kept_on_the_wire.py -q
"""
import json
import logging
import os
import tempfile
import uuid

os.environ.setdefault('HEVOLVE_DB_PATH', ':memory:')
os.environ.setdefault('HEVOLVE_CACHE_DIR', tempfile.mkdtemp())

from types import SimpleNamespace  # noqa: E402
from unittest.mock import MagicMock, patch  # noqa: E402

import pytest  # noqa: E402

from tests.conftest import refuse_all_network  # noqa: E402

PERSON = 'silent-owner-77'
HEARD = 'so I told him we would leave by six and he said that was fine'
ANSWER = 'It is 31 degrees and humid in Chennai today.'
TOOL = 'stay_silent'


@pytest.fixture(scope='module')
def hie():
    import hart_intelligence_entry
    return hart_intelligence_entry


@pytest.fixture
def chat(hie, tmp_path, monkeypatch):
    """One person's reusable agent behind the real /chat.  ``chat.turn`` is
    what the model does inside the turn; the stand-in begins and ends the
    turn as reuse_recipe.chat_agent and its loop exits do."""
    prompts = tmp_path / 'prompts'
    prompts.mkdir()
    import core.cache_loaders as cache_loaders
    import core.recipe_sync as recipe_sync
    from core import agent_tools
    from hartos import helper
    from hartos.threadlocal import thread_local_data
    from integrations.agent_engine import agent_daemon, dispatch
    from integrations.social import chat_messages, rate_limiter
    from integrations.social.auth import generate_jwt
    refuse_all_network(monkeypatch)
    monkeypatch.setattr(dispatch, '_last_user_chat_at', dispatch._last_user_chat_at)
    monkeypatch.delenv('HEVOLVE_API_KEY', raising=False)
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    monkeypatch.setitem(hie.app.config, 'PROPAGATE_EXCEPTIONS', True)
    monkeypatch.setattr(hie, 'PROMPTS_DIR', str(prompts))
    monkeypatch.setattr(cache_loaders, 'PROMPTS_DIR', str(prompts))
    monkeypatch.setattr(rate_limiter._limiter, 'check', lambda *a, **k: True)
    monkeypatch.setattr(recipe_sync, 'pull_recipe', lambda *a, **k: False)
    monkeypatch.setattr(chat_messages, 'persist_and_publish_async', MagicMock())
    for name in ('_persist_language', '_cleanup_stale_agents', '_record_lifecycle',
                 'publish_async'):
        monkeypatch.setattr(hie, name, lambda *a, **k: None)
    spoken = MagicMock()
    monkeypatch.setattr(hie, '_tts_synthesize_and_publish', spoken)
    monkeypatch.setattr(hie, '_tune_resonance_after_chat', lambda *a, **k: {})
    monkeypatch.setattr(hie, 'get_memory', lambda **k: None)
    monkeypatch.setattr(hie, '_get_or_create_graph', lambda *a, **k: None)
    monkeypatch.setattr(hie, 'pooled_get', MagicMock(side_effect=ConnectionError('no cloud')))
    monkeypatch.setattr(hie, 'pooled_post', MagicMock())
    monkeypatch.setattr(agent_daemon, '_flow_recipe_exists', lambda _pid: True)

    pid = str(uuid.uuid4().int % 10 ** 11)
    (prompts / f'{pid}.json').write_text(json.dumps({
        'name': 'Weather Buddy', 'goal': "Tell the person today's weather",
        'prompt_id': pid, 'creator_user_id': PERSON,
        'flows': [{'flow_name': 'main', 'persona': 'Planner',
                   'actions': ['Tell the weather'], 'sub_goal': 'weather'}]}))
    (prompts / f'{pid}_0_recipe.json').write_text(json.dumps(
        {'status': 'completed', 'actions': []}))

    state = SimpleNamespace(turn=lambda: None, seen=[], turns=0)

    def _reuse_turn(_user_id, _text, _prompt_id, _file_id, _request_id):
        state.turns += 1
        helper.clear_pause_request()                 # as chat_agent begins
        state.seen.append({'open_mic': getattr(thread_local_data, 'get_open_mic',
                                               lambda: 'no accessor')()})
        state.turn()
        if helper.pause_requested():                 # as every loop exit reads
            return helper.answer_the_pause(f'{PERSON}_{pid}', 1, 'the test turn')
        return ANSWER
    monkeypatch.setattr(hie, 'chat_agent', _reuse_turn)

    token = generate_jwt(PERSON, 'Silent Owner')
    client = hie.app.test_client()

    def post(text, **extra):
        body = {'prompt': text, 'user_id': PERSON, 'prompt_id': int(pid),
                'request_id': 'msg_%s' % uuid.uuid4().hex[:12],
                'casual_conv': False, 'probe': False, 'intermediate': False,
                'create_agent': False, 'file_id': 0, 'preferred_lang': 'en',
                'tools': None, 'video_req': False, 'media_request': False,
                'media_mode': 'audio', 'autonomous': False, 'agentic_execute': False}
        body.update(extra)
        before = state.turns
        r = client.post('/chat', json=body, headers={'Authorization': 'Bearer ' + token})
        assert state.turns == before + 1, (
            'the turn never reached the agent: %s %s'
            % (r.status_code, r.get_data(as_text=True)[:300]))
        return SimpleNamespace(status=r.status_code, body=r.get_json(silent=True) or {},
                               request_id=body['request_id'])

    yield SimpleNamespace(post=post, state=state, spoken=spoken, pid=pid,
                          agent_tools=agent_tools, helper=helper, tld=thread_local_data)
    key = f'{PERSON}_{pid}'
    for table in (hie.review_agents, hie.conversation_agent, hie._gather_turn_counts):
        table.pop(key, None)
    if pid in hie.first_promts:
        hie.first_promts.remove(pid)
    helper.clear_pause_request()


# -- the wire ---------------------------------------------------------------------

def test_a_turn_whose_model_called_the_tool_is_answered_kept(hie, chat, caplog):
    """THE CASE: an open-mic final, the turn's model calls stay_silent, and
    /chat answers with no words, `kept` true and the silent reason; nothing
    is spoken; one log line says so, with ids and no words."""
    chat.state.turn = chat.agent_tools.stay_silent
    # The app's own logger does not hand its lines to the root logger, so the
    # capture listens on it directly.
    hie.app.logger.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger=hie.app.logger.name):
            r = chat.post(HEARD, open_mic=True)
    finally:
        hie.app.logger.removeHandler(caplog.handler)

    assert r.status == 200, r.body
    assert r.body == {'text': '', 'response': '', 'kept': True,
                      'reason': hie._SILENT_FINAL_REASON, 'request_id': r.request_id}
    assert hie._SILENT_FINAL_REASON != hie._KEPT_FINAL_REASON
    from integrations.channels.chat_contract import chat_turn_kept
    assert chat_turn_kept(r.status, r.body), 'the one reader does not read it as kept'
    assert not chat.spoken.called, 'a silent turn was spoken'
    lines = list(dict.fromkeys(
        rec.getMessage() for rec in caplog.records
        if r.request_id in rec.getMessage() and TOOL in rec.getMessage()))
    assert len(lines) == 1, lines
    assert 'silent' in lines[0]
    assert not any(HEARD in rec.getMessage() for rec in caplog.records
                   if TOOL in rec.getMessage()), "the person's words were logged"


def test_an_open_mic_turn_that_does_not_call_the_tool_is_answered(hie, chat):
    """Undecided = answer: silence needs the call."""
    r = chat.post(HEARD, open_mic=True)
    assert r.status == 200 and r.body.get('response') == ANSWER, r.body
    assert 'kept' not in r.body
    assert chat.spoken.called, 'the answer was not spoken'


def test_the_tool_and_a_delivered_send_is_an_answered_turn(hie, chat):
    """A turn that also sent the person words is answered, whichever came
    first: the send or the call."""
    from core.tool_refusal import ToolRefused

    def send_then_call():
        chat.helper.words_reached_the_person()       # the send tool, delivered
        with pytest.raises(ToolRefused):             # the executor answers the model
            chat.agent_tools.stay_silent()

    def call_then_send():
        chat.agent_tools.stay_silent()
        chat.helper.words_reached_the_person()

    for what in (send_then_call, call_then_send):
        chat.state.turn = what
        r = chat.post(HEARD, open_mic=True)
        assert r.status == 200 and r.body.get('response') == ANSWER, (what.__name__, r.body)
        assert 'kept' not in r.body, what.__name__


def test_a_typed_turn_that_calls_the_tool_is_answered(hie, chat):
    from core.tool_refusal import ToolRefused
    out = []

    def call():
        try:
            chat.agent_tools.stay_silent()
        except ToolRefused as refused:               # the executor answers the model
            out.append(str(refused))
    chat.state.turn = call
    r = chat.post('what is the weather in Chennai today?')
    assert r.status == 200 and r.body.get('response') == ANSWER, r.body
    assert 'kept' not in r.body
    assert out and 'typed' in out[0], out


def test_an_empty_reply_is_not_typed_kept(hie, chat, monkeypatch):
    """A turn that failed to write anything is not silence: it is answered
    as before this change (no `kept`), so the page's own fallback still
    runs."""
    def _wrote_nothing(*_a, **_k):
        chat.state.turns += 1
        return ''
    monkeypatch.setattr(hie, 'chat_agent', _wrote_nothing)
    r = chat.post(HEARD, open_mic=True)
    assert r.status == 200, r.body
    assert 'kept' not in r.body


def test_the_open_mic_fact_is_the_turns_own(hie, chat):
    """R6: set on every /chat, False included, and gone with the request, so
    a typed turn on a reused thread is never seeded as an open-mic one."""
    chat.post(HEARD, open_mic=True)
    assert chat.tld.get_open_mic() is False, 'the fact outlived its request'
    chat.tld.set_open_mic(True)                     # a stale value on a pooled thread
    chat.post('what is the weather in Chennai today?')
    chat.post(HEARD, open_mic=False)
    assert [s['open_mic'] for s in chat.state.seen] == [True, False, False]
    assert chat.tld.get_open_mic() is False


def test_a_silent_turn_never_silences_the_next_request_on_the_thread(hie, chat):
    chat.state.turn = chat.agent_tools.stay_silent
    assert chat.post(HEARD, open_mic=True).body.get('kept') is True
    chat.state.turn = lambda: None
    r = chat.post(HEARD, open_mic=True)
    assert r.body.get('response') == ANSWER and 'kept' not in r.body, r.body


# -- the one kept writer -------------------------------------------------------------

def test_both_kept_answers_come_from_one_writer(hie):
    with hie.app.test_request_context('/chat', method='POST', json={}):
        for reason in (hie._KEPT_FINAL_REASON, hie._SILENT_FINAL_REASON):
            answer, status = hie._kept_reply('msg_1', reason)
            assert status == 200
            assert answer.get_json() == {'text': '', 'response': '', 'kept': True,
                                         'reason': reason, 'request_id': 'msg_1'}


# -- the replay of kept messages -------------------------------------------------------

def _kept(words, request_id, open_mic=None):
    body = {'user_id': 'u1', 'prompt_id': 'p1', 'prompt': 'x'}
    one = {'body': body, 'request_id': request_id, 'words': words,
           'headers': {}, 'peer': '127.0.0.1'}
    if open_mic is not None:
        body['open_mic'] = open_mic
        one['open_mic'] = open_mic
    return one


def _replay(hie, kept, answer=(200, {'response': 'Great, ball!'})):
    replayed, published = [], []
    with patch.object(hie, '_replay_chat',
                      side_effect=lambda body, *_a, **_k: replayed.append(body) or answer), \
            patch('core.peer_link.crossbar_publish.publish_agent_message',
                  side_effect=lambda **k: published.append(k) or True):
        hie._read_kept_messages('u1', 'p1', kept)
    assert len(replayed) == 1, replayed
    return replayed[0], published


def test_a_replay_of_only_open_mic_finals_keeps_its_mark(hie):
    body, _ = _replay(hie, [_kept('Bravo, guys', 'msg_1', True),
                            _kept('see you at six', 'msg_2', True)])
    assert body.get('open_mic') is True
    assert body['prompt'] == 'Bravo, guys\nsee you at six'


def test_a_replay_with_one_typed_message_carries_no_mark(hie):
    """A typed message in the batch was sent to the agent: the turn that
    reads it is answered, so it is never offered silence."""
    for kept in ([_kept('Bravo, guys', 'msg_1', True), _kept('ball', 'msg_2')],
                 [_kept('ball', 'msg_1', False), _kept('Bravo, guys', 'msg_2', True)],
                 [_kept('ball', 'msg_1'), _kept('bat', 'msg_2')]):
        body, _ = _replay(hie, kept)
        assert 'open_mic' not in body, kept


def test_an_empty_kept_final_does_not_decide_the_mark(hie):
    """A kept record with no words is not read, so it has no say."""
    body, _ = _replay(hie, [_kept('Bravo, guys', 'msg_1', True), _kept('  ', 'msg_2')])
    assert body.get('open_mic') is True


def test_a_replay_that_stayed_silent_publishes_nothing_and_warns_of_nothing(hie, caplog):
    silent = (200, {'text': '', 'response': '', 'kept': True,
                    'reason': hie._SILENT_FINAL_REASON, 'request_id': 'msg_2'})
    with caplog.at_level(logging.INFO):
        _body, published = _replay(hie, [_kept('Bravo, guys', 'msg_1', True),
                                         _kept('see you at six', 'msg_2', True)], silent)
    assert published == []
    assert not [rec for rec in caplog.records if rec.levelno >= logging.WARNING
                and 'kept messages' in rec.getMessage()], caplog.text


# -- the contract's words ------------------------------------------------------------

def test_the_contract_reads_both_kept_meanings(hie):
    from integrations.channels.chat_contract import chat_turn_kept
    for reason in (hie._KEPT_FINAL_REASON, hie._SILENT_FINAL_REASON):
        assert chat_turn_kept(200, {'text': '', 'response': '', 'kept': True,
                                    'reason': reason})
    assert not chat_turn_kept(200, {'text': '', 'response': ''})
    assert not chat_turn_kept(500, {'kept': True})


# -- review rv_d947 -------------------------------------------------------------------

def test_a_silent_turn_of_a_matched_agent_is_answered_kept(hie, chat):
    """rv_d947 F2: an autonomous create request whose words match an existing
    agent runs that agent's REUSE turn.  A silent turn there was an empty
    200 with no JSON, which a client reads as a failed reply."""
    chat.state.turn = chat.agent_tools.stay_silent
    # A prompt id with no agent behind it, so the request is a create request
    # and the words are matched against the agents that exist.
    new_id = int(chat.pid) + 1
    with patch('integrations.agentic_router.find_matching_agent',
               return_value={'agent_id': chat.pid, 'name': 'Weather Buddy'}) as match:
        r = chat.post(HEARD, open_mic=True, create_agent=True, autonomous=True,
                      prompt_id=new_id)
    assert match.called, 'precondition: the turn took the matched-agent branch'
    assert r.status == 200
    assert r.body == {'text': '', 'response': '', 'kept': True,
                      'reason': hie._SILENT_FINAL_REASON, 'request_id': r.request_id}, r.body
    assert not chat.spoken.called


def test_the_no_words_reply_is_one_object_with_its_home_in_core():
    """rv_d947 F3 (core never imports integrations): TURN_KEPT lives in
    core.constants; the chat contract hands on the same object."""
    from core import agent_tools, constants
    from integrations.channels import chat_contract
    assert chat_contract.TURN_KEPT is constants.TURN_KEPT
    assert agent_tools.silent_turn_reply() is constants.TURN_KEPT
    assert constants.TURN_KEPT == '' and repr(constants.TURN_KEPT) == 'TURN_KEPT'
