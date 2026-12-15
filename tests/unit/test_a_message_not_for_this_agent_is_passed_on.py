"""A message that is not for this agent goes to the agent it is for, or to
casual chat, and the answer comes back marked as theirs.

Owner 2026-12-12 (#363): "when the current user request does not concern this
agent the agent shd be able to send that message to concerning agent or casual
chat"; and "all code already exists do not create a parallel path".  The
owner's pick of what the person sees: the agent passes it on, the answer comes
back in the same chat marked as the answerer's, and the chat never switches.

Nothing new carries it.  The REUSE agent is told (agentic_router.PASS_IT_ON_RULE,
in its own prompt) to pass such a message on with the tools it already has:
request_tools hands it ask_agent (on need, core.agent_tool_menu.ON_NEED_TOOLS),
and ask_agent asks the agent by its name, or this computer's own assistant by
'casual chat' (agent_turn_reply with no prompt_id).

The agents are built by the REAL reuse_recipe.create_agents_for_user (the
reuse_agents fixture of test_reuse_scheduler_stays_gated: scripted, no LLM, no
network).  The boundary is mocked: the HTTP post, the backend URL, the token
mint and the prompts folder.

    python -m pytest tests/unit/test_a_message_not_for_this_agent_is_passed_on.py -q -p no:cacheprovider
"""
import json
from unittest.mock import Mock

import pytest

from tests.unit.test_create_loop_end_to_end import (  # noqa: F401  (fixture)
    PROMPT_ID, USER_ID, create_env)
from tests.unit.test_reuse_scheduler_stays_gated import (  # noqa: F401  (fixture)
    reuse_agents)

ANSWER = 'Paris is the capital of France.'


@pytest.fixture
def chat_posts(reuse_agents, monkeypatch):
    """Every /chat post the turn makes, answered with ANSWER."""
    env = reuse_agents[0]
    import core.http_pool
    import core.platform_paths
    import core.port_registry
    from integrations.agent_engine import dispatch
    monkeypatch.setattr(core.platform_paths, 'get_recipe_prompts_dir',
                        lambda: str(env.prompts))
    posts = []

    def fake_post(url, json=None, headers=None, timeout=None, **kw):
        posts.append({'url': url, 'json': json})
        return Mock(status_code=200, json=lambda: {'response': ANSWER},
                    text='')

    monkeypatch.setattr(core.http_pool, 'pooled_post', fake_post)
    monkeypatch.setattr(core.port_registry, 'get_local_backend_url',
                        lambda: 'http://this-node')
    monkeypatch.setattr(
        dispatch, '_internal_auth_headers',
        lambda user_id='x', username=None, role='admin', lane=None, rid=None:
            {'Authorization': 'Bearer t'})
    return posts


def test_the_reuse_agent_is_told_to_pass_on_a_message_not_for_it(
        reuse_agents):
    """FAILS BEFORE #363: nothing in the agent's prompt says what to do with
    words that are not about its goal, so it tried them itself (live 12-11,
    #359: an overheard line to Quick Lesson Bot got a promise to make a
    lullaby that nothing made)."""
    from integrations.agentic_router import PASS_IT_ON_RULE
    _env, _rr, built, _scheduler, _params = reuse_agents
    assert PASS_IT_ON_RULE in built[0].system_message


def test_the_tools_the_rule_names_carry_it_to_casual_chat(
        reuse_agents, chat_posts):
    """FAILS BEFORE #363 (ask_agent had no casual chat).  The route the rule
    names, run on the real REUSE group: request_tools attaches ask_agent, and
    ask_agent with 'casual chat' runs this computer's own assistant as the
    person, its answer marked as casual chat's."""
    from integrations.agentic_router import ASK_AGENT_TOOL, CASUAL_CHAT
    env, rr, built, _scheduler, _params = reuse_agents
    with env.app.app_context():
        attached = built[0]._function_map['request_tools'](need=ASK_AGENT_TOOL)
    assert ASK_AGENT_TOOL in attached, attached
    arguments = json.dumps({'agent': 'casual chat',
                            'request': 'what is the capital of France'})
    agent, _ = rr._agent_that_executes(built[2], {'tool_calls': [{
        'id': 'call_pass_1', 'type': 'function',
        'function': {'name': ASK_AGENT_TOOL, 'arguments': arguments}}]})
    assert agent is not None, 'no agent in the group can run ask_agent'
    with env.app.app_context():
        _ok, result = agent.execute_function(
            {'name': ASK_AGENT_TOOL, 'arguments': arguments})
    assert result['content'] == f'{CASUAL_CHAT} answered:\n{ANSWER}'
    assert len(chat_posts) == 1
    body = chat_posts[0]['json']
    assert chat_posts[0]['url'] == 'http://this-node/chat'
    assert body['prompt_id'] is None
    assert body['user_id'] == str(USER_ID)
    assert body['prompt'] == 'what is the capital of France'
    assert body['channel_context'] == {'source_kind': 'agent',
                                       'source_id': str(PROMPT_ID)}
