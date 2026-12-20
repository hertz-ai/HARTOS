"""A named tool_choice reaches the node's own llama-server alone (#444b).

MEASURED 19 Dec 2026.  REUSE forces one Helper call to one tool
(hartos/reuse_recipe.py::_reuse_forced_tool_reply, 14d4b713a; used again by
99b131d1d).  It sends tool_choice {'type': 'function', 'function': {'name': X}}
and keeps the step's whole tools list.  On our llama-server (build 12858,
bf062c601, Qwen 'peg-native') a named choice acts like 'required': the model
must call a tool, but any tool offered.  hevolve-66e6 saw it live at 11:38:48
IST: send_message_to_user was forced with 4 tools offered, and the 4B called
get_data_by_key twice.  Lane hartos-c9 re-measured it on :8081 (0.8B, synthetic
prompt; D:/HART/lanes/reviews/hartos-c9/forced444/probe_8081.json):
  - tools [get_weather, send] with named send -> get_weather 3/3;
  - tools [send] with named send -> send 3/3.

A per-call tools= on the forced create() cannot fix it.  autogen 0.2.37 builds
{**params, **config_list[i]}, and llm_config's tools sit in every config-list
entry, so the step's list always wins.  The design
(D:/HART/lanes/reviews/hartos-c9/forced444/design.md) narrows the tools at the
wire, beside ContextFit.compact_tool_schema: a body whose tool_choice names one
offered tool goes to the node's own llama-server with that tool alone.  Every
other body is unchanged.

These tests drive the real ContextFit.trim_to_budget, and the real hook on the
real httpx through the real openai SDK.  The model server is the real HTTP
server of tests/unit/loading_engine.py, which keeps each body it receives.

Expected at HEAD 38448ac75 (no product code yet):
    RED    test_trim_sends_only_the_named_tool,
           test_two_entries_with_the_named_name_send_the_first,
           test_the_hook_sends_and_records_only_the_named_tool,
           test_the_async_hook_sends_only_the_named_tool
    GREEN  test_trim_leaves_every_other_choice_unchanged (x7),
           test_trim_leaves_a_lone_tool_unchanged,
           test_the_hook_leaves_required_unchanged,
           test_a_hosted_model_gets_the_body_unchanged
           (they pin "unchanged")

    python -m pytest tests/unit/test_a_named_tool_choice_reaches_the_server_alone.py -v
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

httpx = pytest.importorskip('httpx')
openai = pytest.importorskip('openai')

from tests.unit.loading_engine import (  # noqa: E402,F401  (fixtures)
    answer, hooked, loading, turn)
from tests.unit.test_claude_day_cap_holds_mid_turn import _pristine  # noqa: E402

SEND = 'send_message_to_user'
READ = 'get_data_by_key'
WEATHER = 'get_weather'
RID = 'rq-444b-wire-1'          # a person's turn (no daemon_ prefix)


def _tool(name, description=None):
    return {'type': 'function',
            'function': {'name': name,
                         'description': description or f'does {name}',
                         'parameters': {'type': 'object',
                                        'properties': {'text': {'type': 'string'}},
                                        'required': ['text']}}}


TOOLS = [_tool(READ), _tool(WEATHER), _tool(SEND)]
NAMED = {'type': 'function', 'function': {'name': SEND}}


def _names(tools):
    return [t['function']['name'] for t in tools or []]


def _body(tool_choice=None, tools=None):
    body = {'model': 'local', 'max_tokens': 64,
            'messages': [{'role': 'system', 'content': 'You help.'},
                         {'role': 'user', 'content': 'tell them it is sunny'}],
            'tools': copy.deepcopy(TOOLS if tools is None else tools)}
    if tool_choice is not None:
        body['tool_choice'] = tool_choice
    return body


@pytest.fixture
def fit(monkeypatch):
    """The real ContextFit on a 12,288-token slot (the desktop's), asked
    nothing over HTTP: every body here is far under the budget."""
    import core.llm_outbound_logger as wire
    monkeypatch.setattr(wire, '_get_budget_per_slot', lambda: 12288)
    return wire


# --- ContextFit.trim_to_budget -----------------------------------------------------

def test_trim_sends_only_the_named_tool(fit):
    """RED at HEAD: the body keeps all three tools, so the server may call any."""
    body = _body(NAMED)
    before = copy.deepcopy(body)
    out = fit.ContextFit.trim_to_budget(body)[0]
    assert _names(out.get('tools')) == [SEND], (
        'a named tool_choice reached the wire with other tools offered: '
        f"{_names(out.get('tools'))}")
    assert out['tool_choice'] == NAMED
    assert out['tools'][0] == fit.ContextFit.compact_tool_schema(
        {'tools': [_tool(SEND)]})[0]['tools'][0], 'the kept entry is not the named one'
    assert body == before, 'the caller body was changed in place'
    assert fit._schema_tokens(out, None) < fit._schema_tokens(before, None), (
        'the budget still counts the tools that were taken off')


@pytest.mark.parametrize('tool_choice', [
    'required', 'auto', 'none', None,
    {'type': 'function', 'function': {'name': 'not_offered'}},
    {'type': 'function'},
    {'type': 'function', 'function': None},
], ids=['required', 'auto', 'none', 'absent', 'name-not-offered',
        'no-function', 'function-none'])
def test_trim_leaves_every_other_choice_unchanged(fit, tool_choice):
    """GREEN at HEAD, and after: only a named choice of an offered tool
    narrows.  A name the body does not offer keeps every tool (the list is
    never left empty) and its choice, as today."""
    body = _body(tool_choice)
    out = fit.ContextFit.trim_to_budget(body)[0]
    assert _names(out.get('tools')) == [READ, WEATHER, SEND]
    assert out.get('tool_choice') == tool_choice


def test_trim_leaves_a_lone_tool_unchanged(fit):
    """GREEN at HEAD, and after: one tool offered is already alone."""
    out = fit.ContextFit.trim_to_budget(_body(NAMED, tools=[_tool(SEND)]))[0]
    assert _names(out.get('tools')) == [SEND]
    assert out['tool_choice'] == NAMED


def test_two_entries_with_the_named_name_send_the_first(fit):
    """RED at HEAD: exactly one tool goes out, the first entry of that name."""
    tools = [_tool(READ), _tool(SEND, 'first send'), _tool(SEND, 'second send')]
    out = fit.ContextFit.trim_to_budget(_body(NAMED, tools=tools))[0]
    assert _names(out.get('tools')) == [SEND], _names(out.get('tools'))
    assert out['tools'][0]['function']['description'] == 'first send'


# --- the hook on httpx --------------------------------------------------------------

def _create(base, **extra):
    client = openai.OpenAI(base_url=base + '/v1', api_key='dummy', max_retries=0,
                           timeout=10.0)
    with turn(RID):
        client.chat.completions.create(
            model='local', messages=_body()['messages'], tools=copy.deepcopy(TOOLS),
            **extra)


def _logged(tmp_path):
    path = tmp_path / 'logs' / 'llm_outbound.jsonl'
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()
            if line.strip()]


def test_the_hook_sends_and_records_only_the_named_tool(hooked, tmp_path):
    """RED at HEAD: the node's own server receives all three tools, and the
    outbound record shows all three."""
    e = hooked.engine
    e.answers(answer('ok'))
    _create(e.base, tool_choice=NAMED)
    assert len(e.hits) == 1, len(e.hits)
    sent = e.hits[0]
    assert _names(sent.get('tools')) == [SEND], (
        f"the server got {_names(sent.get('tools'))} with a named choice of {SEND}")
    assert sent['tool_choice'] == NAMED
    hooked.hook._close_handle()
    rows = [r for r in _logged(tmp_path) if r.get('request_id') == RID]
    assert rows, 'no outbound record for the turn'
    assert _names(rows[-1]['body'].get('tools')) == [SEND], (
        'the outbound record does not show what the server got')


def test_the_hook_leaves_required_unchanged(hooked):
    """GREEN at HEAD, and after."""
    e = hooked.engine
    e.answers(answer('ok'))
    _create(e.base, tool_choice='required')
    assert _names(e.hits[0].get('tools')) == [READ, WEATHER, SEND]
    assert e.hits[0]['tool_choice'] == 'required'


def test_a_hosted_model_gets_the_body_unchanged(hooked):
    """GREEN at HEAD, and after: a server that is not the node's own
    llama-server honours a named choice itself, and the wire leaves its
    bodies alone."""
    hosted = hooked.another_engine()
    hosted.answers(answer('ok'))
    _create(hosted.base, tool_choice=NAMED)
    assert len(hosted.hits) == 1, len(hosted.hits)
    assert _names(hosted.hits[0].get('tools')) == [READ, WEATHER, SEND]
    assert hosted.hits[0]['tool_choice'] == NAMED


def test_the_async_hook_sends_only_the_named_tool(loading, monkeypatch):
    """RED at HEAD: AsyncClient is the second send site (langchain's async
    invokes).  This venv's httpx 0.24.1 with httpcore 1.0.9 cannot make a real
    async request (task #204), so the transport here is httpx's MockTransport,
    beneath the real async hook, on a port the hook treats as the node's own."""
    monkeypatch.setattr(httpx.AsyncClient, 'send', _pristine(httpx.AsyncClient.send))
    loading.hook._install_async_patch(httpx)
    seen = []

    def _handler(request):
        seen.append(json.loads(bytes(request.content).decode('utf-8')))
        return httpx.Response(200, json=answer('ok')[1])

    async def _call():
        client = openai.AsyncOpenAI(
            base_url=loading.engine.base + '/v1', api_key='dummy', max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)))
        try:
            await client.chat.completions.create(
                model='local', messages=_body()['messages'],
                tools=copy.deepcopy(TOOLS), tool_choice=NAMED)
        finally:
            await client.close()

    with turn(RID):
        asyncio.run(_call())
    assert len(seen) == 1, len(seen)
    assert _names(seen[0].get('tools')) == [SEND], _names(seen[0].get('tools'))
    assert seen[0]['tool_choice'] == NAMED
