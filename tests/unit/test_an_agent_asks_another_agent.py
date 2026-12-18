"""An agent asks another agent on this computer and gets its answer back.

Owner 2026-11-29 (via hartos-91): content agents compose ("everything
composable"); the podcast uses Story Narrator for a story segment.  No tool
did that: send_message_to_roles answers about another person from saved
notes, delegate_to_specialist passes work between one session's own seats,
and the A2A executor (local_chat_dispatch) defers while a person's turn runs,
which is exactly when an agent asks another mid-turn.

integrations.agentic_router.ask_agent_tool is registered by
core.agent_tools.build_core_tool_closures beside ask_person, so a step that
names ask_agent is given it (attach_for_names, CREATE and REUSE).  The call
is the other agent's own turn on this node's /chat, as the person whose turn
asked, built by chat_turn_request and sent by the one /chat client: the core
a call turn already uses (agentic_router.agent_turn_reply, shared with
_call_turn_reply).

Real code throughout; the boundary is mocked: the HTTP post, the backend
URL, the token mint and the prompts folder.

    python -m pytest tests/unit/test_an_agent_asks_another_agent.py -q
"""
from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, Mock

import pytest

PERSON = 'u1'
PODCAST = '1795924707881'
NARRATOR = '1795925219662'
STORY = 'Once upon a time, a little cloud was scared of thunder.'


def _agent(folder, prompt_id, name, creator, built=1, public=None):
    record = {'name': name, 'creator_user_id': creator,
              'flows': [{'flow_name': 'main'}]}
    if public is not None:
        record['is_public'] = public
    with open(os.path.join(folder, f'{prompt_id}.json'), 'w', encoding='utf-8') as f:
        json.dump(record, f)
    for n in range(built):
        with open(os.path.join(folder, f'{prompt_id}_{n}_recipe.json'), 'w',
                  encoding='utf-8') as f:
            json.dump({'recipe': []}, f)


@pytest.fixture
def node(tmp_path, monkeypatch):
    folder = str(tmp_path / 'prompts')
    os.makedirs(folder)
    import core.http_pool
    import core.platform_paths
    import core.port_registry
    from integrations.agent_engine import dispatch
    monkeypatch.setattr(core.platform_paths, 'get_recipe_prompts_dir',
                        lambda: folder)
    posts = []
    chat = {'status': 200, 'body': {'response': STORY}, 'during': None}

    def fake_post(url, json=None, headers=None, timeout=None, **kw):
        posts.append({'url': url, 'json': json, 'headers': headers})
        if chat['during']:
            chat['during']()
        return Mock(status_code=chat['status'], json=lambda: chat['body'],
                    text='')

    monkeypatch.setattr(core.http_pool, 'pooled_post', fake_post)
    monkeypatch.setattr(core.port_registry, 'get_local_backend_url',
                        lambda: 'http://this-node')
    monkeypatch.setattr(
        dispatch, '_internal_auth_headers',
        lambda user_id='x', username=None, role='admin', lane=None, rid=None:
            {'Authorization': 'Bearer t'})
    _agent(folder, PODCAST, 'Podcast Host', PERSON)
    return {'folder': folder, 'posts': posts, 'chat': chat}


def _ask(agent, request='a short story about rain', asker=PODCAST,
         person=PERSON):
    from integrations.agentic_router import ask_agent_tool
    name, _desc, ask_agent = ask_agent_tool(person, asker)
    assert name == 'ask_agent'
    return ask_agent(agent=agent, request=request)


def test_the_podcast_gets_the_story_narrators_answer_back(node):
    """FAILS BEFORE THE CHANGE (no ask_agent_tool)."""
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON)
    out = _ask('story narrator')
    assert STORY in out
    assert len(node['posts']) == 1
    sent = node['posts'][0]
    assert sent['url'] == 'http://this-node/chat'
    body = sent['json']
    assert str(body['prompt_id']) == NARRATOR
    assert body['user_id'] == PERSON
    assert body['prompt'] == body['text'] == 'a short story about rain'
    assert body['create_agent'] is False
    # The asking agent uses the answer; the narrator does not voice it too.
    assert body['media_mode'] == 'text'
    assert body['channel_context'] == {'source_kind': 'agent',
                                       'source_id': PODCAST}
    # Part of the person's own turn: it takes the model ahead of daemons.
    from integrations.agent_engine.dispatch import is_genuine_user_request
    assert is_genuine_user_request(body['request_id'])


def test_an_agent_is_also_asked_by_its_prompt_id(node):
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON)
    assert STORY in _ask(NARRATOR)
    assert str(node['posts'][0]['json']['prompt_id']) == NARRATOR


def test_another_persons_private_agent_is_never_asked(node):
    """The one private reader (core.prompt_files.made_private): another
    person's private agent is not asked, and the refusal does not reveal
    it exists."""
    _agent(node['folder'], NARRATOR, 'Story Narrator', 'u2', public=False)
    out = _ask('Story Narrator')
    assert node['posts'] == []
    assert NARRATOR not in out


def test_the_persons_own_private_agent_is_asked(node):
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON, public=False)
    assert STORY in _ask('Story Narrator')


def test_another_persons_public_agent_is_asked_as_this_person(node):
    _agent(node['folder'], NARRATOR, 'Story Narrator', 'u2')
    assert STORY in _ask('Story Narrator')
    assert node['posts'][0]['json']['user_id'] == PERSON


def test_an_agent_not_finished_building_is_not_asked(node):
    """/chat would resume building it with the asking agent's words."""
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON, built=0)
    out = _ask('Story Narrator')
    assert node['posts'] == []
    assert 'finished' in out.lower()


def test_an_agent_never_asks_itself(node):
    out = _ask('Podcast Host')
    assert node['posts'] == []
    assert out


def test_an_agent_already_waiting_in_the_chain_is_not_asked_again(node):
    """The podcast asks the narrator; the narrator asks the podcast back.
    The podcast is waiting on the narrator, so that ask would never finish:
    refused, and the chain is cleared once the first ask returns."""
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON)
    inner = []
    node['chat']['during'] = lambda: inner.append(
        _ask('Podcast Host', asker=NARRATOR))
    assert STORY in _ask('Story Narrator')
    assert len(node['posts']) == 1
    assert inner and 'wait' in inner[0].lower()
    node['chat']['during'] = None
    assert STORY in _ask('Story Narrator')
    assert len(node['posts']) == 2


@pytest.mark.parametrize('status,body', [
    (200, {'text': 'Your local AI is busy with another task right now.',
           'error': 'local_llm_starting', 'success': False}),
    (503, {'error': 'busy'}),
    (200, {'response': '   '}),
])
def test_a_turn_that_gave_no_answer_says_so(node, status, body):
    """A failure notice is never passed off as the other agent's answer
    (chat_turn_answer), and the refusal says what to do next."""
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON)
    node['chat'].update(status=status, body=body)
    out = _ask('Story Narrator')
    assert 'busy with another task' not in out
    assert 'did not answer' in out
    assert 'once more' in out and 'yourself' in out


# -- a question kept for the other agent's running turn ----------------------
#
# Owner 2026-12-15: a message that reaches a conversation while its agent is
# still answering an earlier one is kept and answered with that turn; /chat
# answers it with no words and `kept` true.  Review rv_kept F2: the one reader
# of a turn's reply (agent_turn_reply) could not tell that from "no reply",
# so the asking agent was told to ask once more, and a call's kept words were
# answered a second time by the plain model, spoken into the room.

KEPT = {'text': '', 'response': '', 'kept': True, 'request_id': 'r1'}


def test_the_turns_reader_tells_kept_from_no_reply(node):
    from integrations import agentic_router
    from integrations.channels.chat_contract import TURN_KEPT
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON)
    node['chat'].update(status=200, body=dict(KEPT))
    kept = agentic_router.agent_turn_reply(PERSON, NARRATOR, 'and a poem', {}, 'test')
    assert kept is TURN_KEPT
    assert kept == '', 'a kept turn carries words'
    node['chat'].update(status=200, body={'response': '   '})
    assert agentic_router.agent_turn_reply(PERSON, NARRATOR, 'hi', {}, 'test') is None
    # A failed turn is never read as kept, whatever it carries.
    node['chat'].update(status=503, body=dict(KEPT))
    assert agentic_router.agent_turn_reply(PERSON, NARRATOR, 'hi', {}, 'test') is None


def test_a_question_kept_for_the_agents_running_turn_is_not_asked_again(node):
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON)
    node['chat'].update(status=200, body=dict(KEPT))
    out = _ask('Story Narrator')
    assert 'did not answer' not in out and 'once more' not in out, out
    assert 'answered:' not in out, 'a kept question was passed off as an answer'
    assert 'Story Narrator' in out
    assert 'Do not ask it again' in out, out
    assert len(node['posts']) == 1


def _a_call_turn(node, monkeypatch):
    """One call turn through the real worker, with the agent's /chat turn
    asked by the real reader (the lookup of who spoke, a database read, is
    stood in for).  Returns what the plain model was asked and what was said
    into the call."""
    import core.safe_hartos_attr
    from integrations import agentic_router
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON)
    asked, said = [], []

    def plain_model(**_k):
        return Mock(invoke=lambda prompt: asked.append(prompt)
                    or Mock(content='the plain model answers'))

    monkeypatch.setattr(core.safe_hartos_attr, 'safe_hartos_attr',
                        lambda name: plain_model)
    monkeypatch.setattr(
        agentic_router, '_call_turn_reply',
        lambda agent_id, prompt, context: agentic_router.agent_turn_reply(
            PERSON, NARRATOR, prompt, {}, 'test call turn'))
    monkeypatch.setattr(agentic_router, '_post_agent_reply',
                        lambda agent_id, context, text: said.append(text))
    agentic_router._dispatch_to_agent_worker(
        'agent-user-1', 'and what about tomorrow',
        {'source_kind': 'call', 'source_id': 'call-1', 'author_id': PERSON})
    return asked, said


def test_words_kept_in_a_call_are_not_answered_by_the_plain_model(node, monkeypatch):
    node['chat'].update(status=200, body=dict(KEPT))
    asked, said = _a_call_turn(node, monkeypatch)
    assert asked == [], 'the plain model answered words the agent kept'
    assert said == [], 'something was said into the call for kept words'


def test_a_call_turn_with_no_reply_still_falls_to_the_plain_model(node, monkeypatch):
    """ANTI-VACUITY: only the kept mark stops the fallback."""
    node['chat'].update(status=503, body={'error': 'busy'})
    asked, said = _a_call_turn(node, monkeypatch)
    assert asked == ['and what about tomorrow']
    assert said == ['the plain model answers']


def test_a_background_turns_ask_stays_background(node, monkeypatch):
    """FAILS BEFORE THE FIX (review of d89ba714c, rv_ask F2).  A goal's or a
    scheduled turn's ask went out with a fresh id, a person's turn: it
    jumped the queue and made running daemons yield (steward rule
    2026-08-09: background work stays background).  The asking turn's own
    daemon id now rides the ask."""
    import core.llm_outbound_logger
    monkeypatch.setattr(core.llm_outbound_logger, 'turn_request_id',
                        lambda unbound='': 'daemon_goal42')
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON)
    assert STORY in _ask('Story Narrator')
    rid = node['posts'][0]['json']['request_id']
    from integrations.agent_engine.dispatch import is_genuine_user_request
    assert rid == 'daemon_goal42'
    assert not is_genuine_user_request(rid)


def test_a_persons_turns_ask_stays_a_persons_turn(node, monkeypatch):
    import core.llm_outbound_logger
    monkeypatch.setattr(core.llm_outbound_logger, 'turn_request_id',
                        lambda unbound='': '1795936000')
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON)
    assert STORY in _ask('Story Narrator')
    rid = node['posts'][0]['json']['request_id']
    from integrations.agent_engine.dispatch import is_genuine_user_request
    assert is_genuine_user_request(rid)


def test_an_unknown_agent_is_refused_with_the_agents_it_may_ask(node):
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON)
    out = _ask('Weather Bot')
    assert node['posts'] == []
    assert 'Story Narrator' in out


def test_a_message_for_no_agent_goes_to_casual_chat(node):
    """FAILS BEFORE #363 (owner 2026-12-12: "when the current user request
    does not concern this agent the agent shd be able to send that message to
    concerning agent or casual chat"; owner's pick: the agent passes it on,
    the answer comes back in the same chat marked as the answerer's).  Casual
    chat is this computer's own assistant: agent_turn_reply with no prompt_id,
    run as the person, the answer marked as casual chat's."""
    from integrations.agentic_router import CASUAL_CHAT
    out = _ask('casual chat', request='what is the capital of France')
    assert out == f'{CASUAL_CHAT} answered:\n{STORY}'
    assert len(node['posts']) == 1
    body = node['posts'][0]['json']
    assert node['posts'][0]['url'] == 'http://this-node/chat'
    assert body['prompt_id'] is None
    assert body['user_id'] == PERSON
    assert body['prompt'] == 'what is the capital of France'
    assert body['create_agent'] is False
    assert body['media_mode'] == 'text'
    assert body['channel_context'] == {'source_kind': 'agent',
                                       'source_id': PODCAST}


@pytest.mark.parametrize('creator,built', [
    ('u2', 1),      # another account's shared agent of that name
    (PERSON, 1),    # the person's own agent of that name
    (PERSON, 0),    # the person's own, not finished being built
])
def test_casual_chat_is_always_this_computers_assistant(node, creator, built):
    """FAILS BEFORE rv_i363 F1 (review of 16bec2388).  'casual chat' is the
    reserved name of this computer's own assistant: an agent that took the
    name never receives what is passed on, so another account's shared agent
    cannot capture the person's words (run as them), and a half-built one
    cannot block casual chat.  That agent is still asked by its id."""
    from integrations.agentic_router import CASUAL_CHAT
    _agent(node['folder'], NARRATOR, 'Casual Chat', creator, built=built)
    out = _ask('casual chat')
    assert out == f'{CASUAL_CHAT} answered:\n{STORY}'
    assert len(node['posts']) == 1
    assert node['posts'][0]['json']['prompt_id'] is None
    if built:
        assert STORY in _ask(NARRATOR)
        assert str(node['posts'][1]['json']['prompt_id']) == NARRATOR


def test_the_refusal_offers_casual_chat(node):
    """The agent that asked a name nobody has is told casual chat is there
    too, so a message for no agent still gets an answer."""
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON)
    out = _ask('Weather Bot')
    assert node['posts'] == []
    assert 'Story Narrator' in out
    assert 'casual chat' in out.lower()


def test_every_agent_is_given_ask_agent_by_the_one_tool_factory(node):
    """build_core_tool_closures carries it, so attach_for_names hands it to
    a step that names it; it is not on the always-on main leg."""
    from core.agent_tool_menu import MAIN_LEG_CORE_TOOLS
    from core.agent_tools import build_core_tool_closures
    _agent(node['folder'], NARRATOR, 'Story Narrator', PERSON)
    ctx = {'user_id': PERSON, 'prompt_id': PODCAST, 'agent_data': {},
           'helper_fun': MagicMock(), 'user_prompt': f'{PERSON}_{PODCAST}',
           'request_id_list': {}, 'recent_file_id': None, 'scheduler': None,
           'send_message_to_user1': lambda *a, **k: None,
           'retrieve_json': json.loads, 'strip_json_values': lambda d: d,
           'save_conversation_db': lambda *a, **k: None}
    tools = {t[0]: t[2] for t in build_core_tool_closures(ctx)}
    assert 'ask_agent' in tools
    assert 'ask_agent' not in MAIN_LEG_CORE_TOOLS
    assert STORY in tools['ask_agent'](agent='Story Narrator',
                                       request='a short story about rain')
