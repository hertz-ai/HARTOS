"""The conversation-context readers in integrations.audio.addressee: the name
the turn's agent says it has, and the question it still waits on from the
person.  Their consumer is the speaker-turns hint (speaker_turns_live.md S5,
hartos-91's review of the open-mic judge removal).

The open mic's "is this for me?" judge that used to read them is gone (agreed
with the owner 2026-11-30 19:34 IST; owner 2026-12-01: "i still see Heard -
not for me, i thought we already removed as per yesterday's discussion"), and
with it every test here that pinned the judge: the model asked with the name,
the voice hint and the context lines; the quick and the patient judge; no
verdict answering or not; the heard row it wrote.  /chat's side, where every
open-mic final is now the person's turn, is driven through the real route in
test_a_message_sent_while_the_agent_is_busy_is_read.py.

Nothing here reads a model or a mic.
"""
import json
from types import SimpleNamespace
from unittest import mock

import pytest

from integrations.audio import addressee


@pytest.fixture(autouse=True)
def prompts(tmp_path, monkeypatch):
    """The agent's config and saved personality are read from an empty
    prompts folder unless a test writes one there."""
    import core.cache_loaders as cache_loaders
    import core.platform_paths as platform_paths
    monkeypatch.setattr(cache_loaders, 'PROMPTS_DIR', str(tmp_path))
    monkeypatch.setattr(platform_paths, 'get_prompts_dir', lambda: str(tmp_path))
    return tmp_path


def _agent(folder, pid, name, persona_name=None):
    """prompts/<pid>.json as CREATE saves it, and the saved personality."""
    (folder / f'{pid}.json').write_text(json.dumps(
        {'name': name, 'prompt_id': pid, 'goal': 'speech drills for a child'}))
    if persona_name is not None:
        (folder / f'{pid}_personality.json').write_text(json.dumps(
            {'agent_name': f'skill.local.agent_{pid}', 'role': 'speech coach',
             'persona_name': persona_name}))


def test_the_agents_name_is_the_name_it_says_it_has(prompts):
    _agent(prompts, '343', 'Arjun')
    assert addressee._agent_name('343') == 'Arjun'


def test_an_agent_without_a_given_name_has_the_name_it_speaks(prompts):
    """427 of 1236 desktop configs are named "Agent <id>": such an agent
    says its saved persona name (spoken_name), so that is its name here."""
    _agent(prompts, '95568353503', 'Agent 95568353503', persona_name='Meera')
    assert addressee._agent_name('95568353503') == 'Meera'


@pytest.mark.parametrize('prompt_id', [None, '', '404404'])
def test_a_turn_with_no_agent_of_its_own_has_no_name_and_is_nunba(prompt_id):
    assert addressee._agent_name(prompt_id) is None
    assert addressee.ASSISTANT_NAME == 'Nunba'


def test_the_open_question_is_the_turns_agents_own_with_its_words():
    """The open ask read is this agent's own ask of the person's turns
    (person_ask.open_ask_ids), never another agent's or background work's,
    and its words are the card's title and description (the card keeps the
    reason under 'description', not 'body')."""
    from integrations.agent_engine import person_ask
    card = {'title': 'Agent Arjun asks you', 'description': 'Say ball.'}
    with mock.patch.object(person_ask, 'open_ask_ids',
                           return_value=['older', 'newest']) as ids, \
            mock.patch.object(person_ask, 'read_ask',
                              return_value=(card, 200)) as read:
        assert addressee.open_question('u1', '343') == 'Agent Arjun asks you: Say ball.'
    ids.assert_called_once_with('u1', '343')
    read.assert_called_once_with('newest', 'u1')


def test_an_ask_that_is_no_longer_open_is_no_open_question():
    from integrations.agent_engine import person_ask
    with mock.patch.object(person_ask, 'open_ask_ids', return_value=['gone']), \
            mock.patch.object(person_ask, 'read_ask',
                              return_value=({'reason': 'gone'}, 404)), \
            mock.patch('hartos.lifecycle_hooks.conversation_open_question',
                       return_value=None):
        assert addressee.open_question('u1', '343') is None


def test_a_reader_that_fails_is_no_evidence_never_a_crash():
    with mock.patch.object(addressee, '_open_ask_for',
                           side_effect=RuntimeError('ledger down')), \
            mock.patch('hartos.lifecycle_hooks.conversation_open_question',
                       side_effect=RuntimeError('no session')):
        assert addressee.open_question('u1', '343') is None


def test_the_question_the_running_step_sent_is_the_open_question():
    """hartos-91's review of #303: a send that asks ("Say ball!", expects_reply
    true) opens no card, so the open question is read off the session's live
    chat (lifecycle_hooks.conversation_open_question, the one ask rule),
    from the moment the send went out; a send that only tells opens none."""
    from hartos import lifecycle_hooks as L
    from tests.unit.test_a_banked_step_keeps_no_build_answer import (
        _call, _dispatch, _result)
    chat = SimpleNamespace(messages=[
        _dispatch(1, 'ask the child to say ball'),
        _call('c1', 'send_message_to_user', text='Say ball!', expects_reply=True),
        _result('c1')])
    L.register_groupchat_for_session('u1_5', chat)
    try:
        with mock.patch.object(addressee, '_open_ask_for', return_value=None):
            assert addressee.open_question('u1', 5) == 'Say ball!'
            chat.messages[1] = _call('c1', 'send_message_to_user', text='Well done!',
                                     expects_reply=False)
            assert addressee.open_question('u1', 5) is None
        with mock.patch.object(addressee, '_open_ask_for', return_value='Pick a picture'):
            assert addressee.open_question('u1', 5) == 'Pick a picture'
    finally:
        with L._state_lock:
            L._groupchat_registry.pop('u1_5', None)
