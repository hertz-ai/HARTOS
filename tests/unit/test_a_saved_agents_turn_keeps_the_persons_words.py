"""A saved agent's turn keeps what the person said, not only what it answered.

Found 16 Dec 2026 on the installed desktop, proving the audit trail live
(owner 20 Nov: "every message ... per agent").  When a saved agent answers,
_chat_reply saved the reply under the agent with the turn's request id and
saved the person's words nowhere: that return, like most of /chat's, passes no
``user_prompt``.  Their only copy was one the resonance tuner made, under the
agent 'resonance_tuning', cut to 500 characters and with no request id, so
neither the agent's chat nor its audit trail could show the question beside
the answer.  Over 5 days it was the only copy of 396 of the 570 messages the
tuner saw.

  * /chat's one reply exit saves the person's words of every turn a person
    wrote in an app, as the two input gates left them, once.
  * What a turn is remembered by (SimpleMem, the MemoryGraph) is unchanged.
  * Words that are not the person's, or that their own door already saved,
    are not saved here: a background goal, another agent's ask, a channel
    message, a probe, an interview's wrapped question.
  * The tuner saves no chat row; what it hands to the learner is unchanged.
  * Which words are the person's own, and keeping them on the request for
    the reply exit, belong to the module that keeps every chat row
    (integrations/social/chat_messages.py), not to the /chat entry file
    (owner 17 Dec 2026: SRP, one owner per concern).

The real /chat, REUSE ladder: the ``chat`` fixture of
test_a_silent_open_mic_turn_is_kept_on_the_wire.py (the agent's own turn is the
stand-in, the row writer a mock at its one entry).  The tuner meets the real
WorldModelBridge, as in test_a_camera_caption_stores_no_face.py.

    python -m pytest tests/unit/test_a_saved_agents_turn_keeps_the_persons_words.py -q
"""
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from integrations.social.chat_messages import persist_and_publish_async as real_writer
from tests.unit.test_a_camera_caption_stores_no_face import _Session, _bridge
from tests.unit.test_a_half_built_agent_survives_a_restart import table  # noqa: F401
from tests.unit.test_a_silent_open_mic_turn_is_kept_on_the_wire import (  # noqa: F401
    ANSWER, HEARD, PERSON, chat, hie)

ASKED = 'Will it rain in Chennai this evening?'
#: Longer than the 500 characters the tuner's copy stopped at.
LONG = 'Please remember each of these places for the trip. ' + ' '.join(
    'stop number %d is by the sea.' % n for n in range(1, 40))


def _saved(role=None):
    """The rows the turn handed to the one chat-row writer, as dicts."""
    from integrations.social import chat_messages
    rows = []
    for call in chat_messages.persist_and_publish_async.call_args_list:
        user_id, said_by, content = call.args
        rows.append(dict(call.kwargs, user_id=user_id, role=said_by, content=content))
    return rows if role is None else [r for r in rows if r['role'] == role]


def test_the_persons_words_are_saved_beside_the_agents_reply(chat):  # noqa: F811
    """THE CASE: both sides of one turn, under one agent and one request id."""
    r = chat.post(ASKED, device_id='phone-1')
    assert r.body.get('response') == ANSWER, r.body

    assert [(row['role'], row['content']) for row in _saved()] == [
        ('user', ASKED), ('assistant', ANSWER)]
    for row in _saved():
        assert row['user_id'] == PERSON
        assert str(row['prompt_id']) == chat.pid
        assert row['request_id'] == r.request_id
        assert row['device_id'] == 'phone-1', (
            'the device that sent the turn could not drop its own copy')
        assert row['channel_type'] == 'chat'


def test_long_words_are_saved_whole(chat):  # noqa: F811
    assert len(LONG) > 1000
    chat.post(LONG)
    assert [row['content'] for row in _saved('user')] == [LONG]


def test_a_secret_is_saved_as_the_gate_left_it(chat):  # noqa: F811
    from security.secret_redactor import redact_secrets
    secret = 'sk-' + 'a1B2c3D4e5F6' * 4
    said = f'use the key {secret} for the weather site'
    cleaned, found = redact_secrets(said)
    assert found and secret not in cleaned, 'precondition: the gate hides this'
    chat.post(said)
    assert [row['content'] for row in _saved('user')] == [cleaned]


def test_open_mic_words_that_were_answered_are_saved(chat):  # noqa: F811
    chat.post(HEARD, open_mic=True)
    assert [row['content'] for row in _saved('user')] == [HEARD]


def test_a_turn_the_agent_stayed_silent_on_saves_nothing(chat):  # noqa: F811
    """Speech the agent judged not for it is not filed as a message to it."""
    chat.state.turn = chat.agent_tools.stay_silent
    assert chat.post(HEARD, open_mic=True).body.get('kept') is True
    assert _saved() == []


def _joins(chat, then):  # noqa: F811
    """An agent's turn that a message joined while it ran, ended by ``then``."""
    from flask import request
    from integrations.social.chat_messages import keep_joined_words

    def turn(*args, **kwargs):
        keep_joined_words(request.environ, {
            'request_id': 'msg_joined', 'body': {
                'user_id': PERSON, 'prompt_id': chat.pid, 'device_id': 'phone-1'}},
            'and tomorrow?')
        return then(*args, **kwargs)
    return turn


def test_words_that_joined_the_turn_follow_its_own_words(
        chat, table, monkeypatch):  # noqa: F811
    """In the order said, each under its own request, on the real writer and
    table: its pool has two workers, so three jobs were stored out of order in
    95 of 200 turns (rv_join round 2).  The turn's own words are slow to save
    here, so another worker would pass them every time."""
    persist, done = table.persist, []

    def slow_first(user_id, role, content, **kwargs):
        if content == ASKED:
            time.sleep(0.3)
        done.append(persist(user_id, role, content, **kwargs))
        return done[-1]
    monkeypatch.setattr(table, 'persist', slow_first)
    monkeypatch.setattr(table, 'publish_new', lambda row: None)
    monkeypatch.setattr(table, 'persist_and_publish_async', real_writer)
    chat.state.turn = _joins(chat, lambda *a, **k: ANSWER)
    r = chat.post(ASKED)
    until = time.monotonic() + 10
    while len(done) < 3 and time.monotonic() < until:
        time.sleep(0.02)
    assert [(row['role'], row['content'], row['request_id'])
            for row in table.pull_conversation(PERSON, chat.pid)] == [
        ('user', ASKED, r.request_id), ('user', 'and tomorrow?', 'msg_joined'),
        ('assistant', ANSWER, r.request_id)]


def test_a_silent_turn_saves_no_words_that_joined_it(chat):  # noqa: F811
    """Speech judged not for the agent stays out of its chat (finding 1)."""
    chat.state.turn = _joins(chat, chat.agent_tools.stay_silent)
    assert chat.post(HEARD, open_mic=True).body.get('kept') is True
    assert _saved() == []


@pytest.mark.parametrize('why, body', [
    ('a background goal', {'request_id': 'daemon_goal-7'}),
    ('another agent asked', {'channel_context': {'source_kind': 'agent', 'source_id': '54'}}),
    ('the channel saved it', {'channel_context': {'channel': 'whatsapp', 'chat_id': 'c1'}}),
    ('a probe', {'probe': True}),
    ('an intermediate call', {'intermediate': True}),
    ('an interview wraps the question', {'channel_type': 'interview'}),
])
def test_words_that_are_not_the_persons_own_message_are_not_saved_as_one(
        chat, why, body):  # noqa: F811
    r = chat.post(ASKED, **body)
    assert r.body.get('response'), r.body
    assert _saved('user') == [], why
    assert len(_saved('assistant')) == 1, 'the reply is saved as before'


def test_what_a_turn_is_remembered_by_is_unchanged(hie, chat, monkeypatch):  # noqa: F811
    """A saved agent's turn wrote neither memory store before, and the agent
    keeps its own history; saving the words must not start feeding them."""
    memory, graph = MagicMock(), MagicMock()
    monkeypatch.setattr(hie, 'get_memory', memory)
    monkeypatch.setattr(hie, '_get_or_create_graph', graph)
    chat.post(ASKED)
    assert len(_saved('user')) == 1
    assert not memory.called and not graph.called


def test_a_reply_that_names_the_words_itself_saves_them_once(hie, chat):  # noqa: F811
    """Plain chat and CREATE hand _chat_reply the words; the request carries
    them too.  One row, in the caller's words."""
    from integrations.social.chat_messages import keep_persons_words
    with hie.app.test_request_context('/chat', method='POST',
                                      json={'prompt_id': int(chat.pid)}):
        from flask import request
        keep_persons_words(request.environ, ASKED, 'msg_once')
        hie._chat_reply(PERSON, 'msg_once', ANSWER, user_prompt=ASKED)
    assert [row['content'] for row in _saved('user')] == [ASKED]


# -- the rule, kept with the chat rows --------------------------------------------------

def test_the_chat_rows_module_keeps_a_persons_words_for_one_save():
    from integrations.social import chat_messages
    environ = {}
    chat_messages.keep_persons_words(environ, ASKED, 'msg_1', channel_type='chat')
    assert chat_messages.take_persons_words(environ) == ASKED
    assert chat_messages.take_persons_words(environ) == '', 'one request saves them once'


@pytest.mark.parametrize('why, request_id, kind', [
    ('a background goal', 'daemon_goal-7', {}),
    ('another agent asked', 'msg_1',
     {'channel_context': {'source_kind': 'agent', 'source_id': '54'}}),
    ('the channel saved it', 'msg_1',
     {'channel_context': {'channel': 'whatsapp', 'chat_id': 'c1'}}),
    ('a probe', 'msg_1', {'probe': True}),
    ('an intermediate call', 'msg_1', {'intermediate': True}),
    ('an interview wraps the question', 'msg_1', {'channel_type': 'interview'}),
])
def test_the_chat_rows_module_keeps_no_words_that_are_not_a_persons_own(
        why, request_id, kind):
    from integrations.social import chat_messages
    environ = {}
    chat_messages.keep_persons_words(environ, ASKED, request_id, **kind)
    assert environ == {}, why
    assert chat_messages.take_persons_words(environ) == ''


def test_messages_kept_for_a_later_turn_are_saved_when_it_reads_them(
        hie, chat, monkeypatch):  # noqa: F811
    """Two messages sent while the agent was busy: the one turn that reads
    them saves their words, under the request id its answer carries."""
    from core.peer_link import crossbar_publish
    from integrations.social.auth import generate_jwt
    published = MagicMock(return_value=True)
    monkeypatch.setattr(crossbar_publish, 'publish_agent_message', published)
    headers = {'Authorization': 'Bearer ' + generate_jwt(PERSON, 'Silent Owner')}
    body = {'prompt': 'x', 'user_id': PERSON, 'prompt_id': int(chat.pid),
            'create_agent': False, 'preferred_lang': 'en', 'media_mode': 'audio'}
    hie._read_kept_messages(PERSON, int(chat.pid), [
        {'body': dict(body), 'request_id': 'msg_k1', 'words': 'ball',
         'headers': headers, 'peer': '127.0.0.1'},
        {'body': dict(body), 'request_id': 'msg_k2', 'words': 'bat',
         'headers': headers, 'peer': '127.0.0.1'}])
    assert published.called, 'precondition: the kept turn was answered'
    assert [(row['content'], row['request_id']) for row in _saved()] == [
        ('ball\nbat', 'msg_k2'), (ANSWER, 'msg_k2')]


# -- the tuner's copy ------------------------------------------------------------------

@pytest.fixture
def tuned(monkeypatch, tmp_path):
    """One tuning of one turn through the real bridge: ``rows`` is what it
    added to the chat table, ``heard`` the words handed to the learner."""
    from core.resonance_tuner import ResonanceTuner
    from integrations.agent_engine import world_model_bridge
    from integrations.social import models
    bridge, session, heard = _bridge(), _Session(), []
    monkeypatch.setattr(world_model_bridge, 'get_world_model_bridge', lambda: bridge)
    monkeypatch.setattr(models, 'get_db', lambda: session)
    monkeypatch.setattr(bridge, '_ingest_user_utterance',
                        lambda user_id, text: heard.append((user_id, text)))
    tuner = ResonanceTuner(auto_save=False)
    tuner.analyze_and_tune(PERSON, ASKED, ANSWER, base_dir=str(tmp_path))
    tuner._executor.shutdown(wait=True)              # its hand-off has run
    return SimpleNamespace(rows=session.added, heard=heard, stats=tuner.get_stats())


def test_the_tuner_saves_no_chat_row(tuned):
    assert [(row.role, row.prompt_id) for row in tuned.rows] == []


def test_the_tuner_still_hands_the_words_to_the_learner(tuned):
    assert tuned.heard == [(PERSON, ASKED)]
    assert tuned.stats['total_hevolveai_dispatches'] == 1
