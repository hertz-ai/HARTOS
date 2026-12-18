"""A tool that takes one input gets the model's object as that input, as text.

Live 15 Dec 2026 (installed build #52, RequestID msg_1797362539636_ml9ghc): the
chat model called Request_Resource with the JSON object its description asks
for ("Input: one JSON object with resource_type ..."), the chat agent's parser
passed that object on as the tool input, and LangChain's one-input Tool
refused it ("Too many arguments to single-input tool").  No card was shown,
and the reply told the owner to paste the API key in chat.

The chat agent's format contract (conversational_chat FORMAT_INSTRUCTIONS)
says action_input is a string, so the parser gives a one-input tool the
model's object as JSON text when LangChain would refuse it (any count of keys
other than one).  A one-key object still reaches the tool as its value, as
LangChain already allows, and a tool that takes several inputs (the memory
tools are StructuredTools) still gets the object.

These drive the real get_ans up to the agent run, take the parser it built,
parse the model's own text with it, and run the real tools the way
AgentExecutor does (tool.run(action.tool_input)).

    python -m pytest tests/unit/test_a_one_input_tool_takes_the_models_object.py -q
"""
import json
from unittest.mock import MagicMock

import pytest

from tests.unit.test_a_turns_prompt_parts_never_fail_silently import (  # noqa: F401
    _Ran, _stub_the_turns_heavy_parts)
from tests.unit.test_system_agent_persona_survives import hie  # noqa: F401

# The seven fields REQUEST_RESOURCE_DESCRIPTION asks for, as the model sent them.
ASK = {'resource_type': 'api_key', 'key_name': 'NEWSAPI_API_KEY',
       'label': 'NewsAPI key', 'service': 'NewsAPI', 'used_by': 'news agent',
       'description': "fetch today's headlines for you",
       'where_to_get': 'newsapi.org, Account page'}


def _models_text(action, action_input):
    return ('```json\n' + json.dumps({'action': action, 'action_input': action_input})
            + '\n```')


@pytest.fixture
def turn(hie, monkeypatch):
    """The real get_ans with two real tools; returns (parser, tools, received)."""
    from langchain_classic.agents import Tool
    from langchain_core.tools import StructuredTool
    received = {}

    def ask(text):
        received['Request_Resource'] = text
        return 'asked on the card'

    def remember(key: str, value: str) -> str:
        received['Remember'] = (key, value)
        return 'kept'

    tools = [Tool(name='Request_Resource', func=ask, description='ask for a credential'),
             StructuredTool.from_function(remember, name='Remember',
                                          description='keep a fact')]
    _stub_the_turns_heavy_parts(hie, monkeypatch, lambda *a, **k: 'You are a test agent.')
    monkeypatch.setattr(hie, 'get_tools', lambda *a, **k: tools)
    agent = MagicMock()
    monkeypatch.setattr(hie, 'ConversationalChatAgent', agent)
    monkeypatch.setattr(hie, 'LLMChain', MagicMock())
    monkeypatch.setattr(hie, 'AgentInteractionIngestor', None)
    executor = MagicMock()
    executor.return_value.run.side_effect = _Ran()
    monkeypatch.setattr(hie, 'CustomAgentExecutor', executor)
    with pytest.raises(_Ran):
        hie.get_ans(True, None, user_id='one_input_u1', query='get me the news',
                    custom_prompt='', preferred_lang='en')
    parser = agent.call_args.kwargs['output_parser']
    return parser, {t.name: t for t in tools}, received


def _run(parser, tools, text):
    action = parser.parse(text)
    return tools[action.tool].run(action.tool_input)


def test_an_object_for_a_one_input_tool_reaches_it_as_json_text(turn):
    parser, tools, received = turn
    assert _run(parser, tools, _models_text('Request_Resource', ASK)) == 'asked on the card'
    assert json.loads(received['Request_Resource']) == ASK


def test_tamil_and_hindi_in_the_object_reach_the_tool_as_written(turn):
    # One-input tools such as google_search and Shell_Command use the text as
    # it is, so a \u escape would search or run something the person never
    # wrote (rv_6337 N1).
    parser, tools, received = turn
    words = {'query': 'சென்னை வானிலை', 'lang': 'हिन्दी'}
    _run(parser, tools, _models_text('Request_Resource', words))
    assert 'சென்னை வானிலை' in received['Request_Resource']
    assert 'हिन्दी' in received['Request_Resource']
    assert json.loads(received['Request_Resource']) == words


def test_text_for_a_one_input_tool_reaches_it_unchanged(turn):
    parser, tools, received = turn
    as_text = json.dumps(ASK)
    _run(parser, tools, _models_text('Request_Resource', as_text))
    assert received['Request_Resource'] == as_text


def test_a_one_key_object_for_a_one_input_tool_still_reaches_it_as_its_value(turn):
    # LangChain already accepts this shape: the one value is the input.
    parser, tools, received = turn
    _run(parser, tools, _models_text('Request_Resource', {'query': 'news key'}))
    assert received['Request_Resource'] == 'news key'


def test_an_object_for_a_tool_of_several_inputs_still_reaches_it_as_its_inputs(turn):
    parser, tools, received = turn
    assert _run(parser, tools, _models_text(
        'Remember', {'key': 'colour', 'value': 'teal'})) == 'kept'
    assert received['Remember'] == ('colour', 'teal')
