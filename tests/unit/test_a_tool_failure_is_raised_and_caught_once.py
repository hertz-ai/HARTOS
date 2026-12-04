"""A tool call that cannot be done RAISES; one catch renders it and writes
one log record.

THE OWNER (decision D1, 2026-12-01): one exception contract for tool
failures, captured in one place; "empty search result = failure".

WHAT WAS WRONG (design d2, HEAD 231616f7e; D1's measure on the desktop,
11-02..12-01: 29,707 tool calls)
  * ~5,800 failed calls were logged TOOL EXECUTION SUCCESS: the tool
    RETURNED its failure (ask_person refusals 3,074, google_search 1,614,
    txt2img 817).  Only 288 went through an exception.
  * Two catches wrote two shapes: core.tool_logging's wrapper answered a
    raise with "Tool execution failed: {json}" (LangChain: the first 200
    characters), hartos.helper's executor with refuse() text that no
    credential mask had read.
  * MCP and service tools answered {"success": false} on an HTTP error,
    which core.constants.tool_reply_failed read as work done.

THE RULE
  * A call that cannot be done raises core.tool_refusal.ToolRefused; any
    other exception is an API error.  The executor's one catch
    (hartos.helper.executor_refusal) and the LangChain wrapper
    (plain_errors=True) answer both through ONE renderer,
    core.tool_logging.refusal_for, masked by the credential vault.
  * One record per failed call: [TOOL-CALL-REFUSED] for a refusal,
    "TOOL EXECUTION ERROR: <tool> - ..." with the masked traceback for an
    API error (scripts/agent_tool_harness.py reads that name).  No SUCCESS
    line for it.
  * A JSON tool's refusal (fields=) keeps the tool's whole reply; a note the
    tool wrote itself is kept word for word (person_ask, owner-approved
    G1).

    python -m pytest tests/unit/test_a_tool_failure_is_raised_and_caught_once.py -q
"""
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import textwrap

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import core.tool_logging as tl  # noqa: E402
from core.constants import tool_reply_failed  # noqa: E402
from core.tool_logging import log_tool_execution  # noqa: E402
from core.tool_refusal import (  # noqa: E402
    NOTE_KEY, RETRY_AFTER_FIX, RETRY_LATER, RETRY_NEVER, TELL_THE_PERSON,
    refuse)

SECRET = 'sk-live-not-a-real-key-4417'
ALIAS = '{{secret:SHOP_KEY}}'


def _refused():
    from core.tool_refusal import ToolRefused
    return ToolRefused


class _Lines(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record.getMessage())


@pytest.fixture()
def tool_log(monkeypatch):
    """Every record the tool logger writes, without the UI emit or the real
    vault (both reach outside the process)."""
    monkeypatch.setattr(tl, '_emit_tool_call_stage', lambda name: None)
    monkeypatch.setattr(tl, 'credential_vault', lambda: None)
    handler = _Lines()
    logger = logging.getLogger('agent_logger')
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield handler.records
    logger.removeHandler(handler)
    logger.setLevel(old_level)


class _Vault:
    """The credential vault boundary: resolves nothing, masks SECRET."""

    def resolve_aliases(self, value):
        return value

    def mask_secrets(self, text):
        return str(text).replace(SECRET, ALIAS)


@pytest.fixture()
def executor():
    """The patched autogen executor (hartos.helper.force_apply_autogen_json_fix),
    the path every model tool call takes; restored afterwards."""
    from autogen.agentchat.conversable_agent import ConversableAgent
    from hartos.helper import force_apply_autogen_json_fix
    original = (ConversableAgent.execute_function,
                ConversableAgent.a_execute_function)
    assert force_apply_autogen_json_fix()
    yield ConversableAgent
    (ConversableAgent.execute_function,
     ConversableAgent.a_execute_function) = original


def _executed(agent_cls, tools, name, arguments='{}', run_async=False):
    """One model call named ``name``, run by an agent holding ``tools``;
    returns the reply the model reads."""
    asker = agent_cls('asker', llm_config=False, human_input_mode='NEVER')
    runner = agent_cls('runner', llm_config=False, human_input_mode='NEVER')
    runner.register_function({n: runner._wrap_function(f) for n, f in tools.items()})
    asker.send({'role': 'assistant', 'content': None,
                'tool_calls': [{'id': 'c1', 'type': 'function',
                                'function': {'name': name, 'arguments': arguments}}]},
               runner, request_reply=False, silent=True)
    if run_async:
        _, reply = asyncio.run(runner.a_generate_tool_calls_reply(sender=asker))
    else:
        _, reply = runner.generate_tool_calls_reply(sender=asker)
    return reply['tool_responses'][0]['content']


def _failure_records(records, tool):
    return [r for r in records
            if r.startswith(('[TOOL-CALL-REFUSED]', 'TOOL EXECUTION ERROR:',
                             'TOOL EXECUTION SUCCESS:'))
            and tool in r]


# ---------------------------------------------------------------------------
# The one catch is in place on every path, with no CREATE in the process
# (review rv_c33e F1).  The executor fixture above installs the patch itself,
# so it cannot see whether a process installs it.  It was installed only by
# create_recipe.create_agents; a REUSE turn first after a restart (the
# desktop on 12-04: 642 tool calls, no CREATE that day) ran autogen's own
# executor, and a refusal read "Error: Error: ...", with no record.
# ---------------------------------------------------------------------------
_MARK = '@@ONE_CATCH@@'

#: One fresh process.  argv: repo root, the import order.  'reuse': REUSE's
#: own proxy loads autogen.  'autogen_first': autogen is imported before any
#: hartos module, as hart_intelligence_entry does, so the hook runs while
#: hartos.helper itself is still being imported.  Prints one marked line.
_ONE_CATCH_PROBE = textwrap.dedent('''
    import json, logging, os, sys
    ROOT, ORDER = sys.argv[1], sys.argv[2]
    sys.path.insert(0, ROOT)
    os.chdir(ROOT)
    import pytest
    from tests.conftest import refuse_all_network
    refuse_all_network(pytest.MonkeyPatch())
    if ORDER == 'autogen_first':
        import autogen  # noqa: F401
    import hartos.reuse_recipe as rr
    agent_cls = rr.autogen.ConversableAgent
    import core.tool_logging as tl
    tl._emit_tool_call_stage = lambda name: None
    tl.credential_vault = lambda: None
    records = []

    class Keep(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())
    log = logging.getLogger('agent_logger')
    log.addHandler(Keep())
    log.setLevel(logging.DEBUG)
    from core.tool_refusal import ToolRefused

    @tl.log_tool_execution
    def get_data_by_key(key: str) -> str:
        raise ToolRefused('get_data_by_key', 'no value is stored under teach.1',
                          'call get_saved_keys first')
    asker = agent_cls('asker', llm_config=False, human_input_mode='NEVER')
    runner = agent_cls('runner', llm_config=False, human_input_mode='NEVER')
    runner.register_function(
        {'get_data_by_key': runner._wrap_function(get_data_by_key)})
    asker.send({'role': 'assistant', 'content': None,
                'tool_calls': [{'id': 'c1', 'type': 'function', 'function': {
                    'name': 'get_data_by_key',
                    'arguments': '{"key": "teach.1"}'}}]},
               runner, request_reply=False, silent=True)
    _, reply = runner.generate_tool_calls_reply(sender=asker)
    print(%r + json.dumps({
        'reply': reply['tool_responses'][0]['content'],
        'records': [r for r in records if r.startswith(
            ('[TOOL-CALL-REFUSED]', 'TOOL EXECUTION ERROR:',
             'TOOL EXECUTION SUCCESS:'))]}), flush=True)
    os._exit(0)
''' % _MARK)


def _one_catch_in_a_fresh_process(order):
    proc = subprocess.run(
        [sys.executable, '-c', _ONE_CATCH_PROBE, ROOT, order],
        capture_output=True, text=True, encoding='utf-8', errors='replace',
        cwd=ROOT, timeout=900,
        env=dict(os.environ, HEVOLVE_PEER_LINK_RELAY='0',
                 PYTHONIOENCODING='utf-8'))
    lines = [ln for ln in proc.stdout.splitlines() if ln.startswith(_MARK)]
    assert lines, ('the probe printed no result (exit %s)\nSTDOUT:%s\nSTDERR:%s'
                   % (proc.returncode, proc.stdout[-1500:], proc.stderr[-3000:]))
    return json.loads(lines[-1][len(_MARK):])


@pytest.mark.parametrize('order', ['reuse', 'autogen_first'])
def test_a_reuse_process_with_no_create_answers_through_the_one_catch(order):
    got = _one_catch_in_a_fresh_process(order)
    assert got['reply'] == refuse('get_data_by_key',
                                  'no value is stored under teach.1',
                                  'call get_saved_keys first'), got
    assert not got['reply'].startswith('Error: Error:'), got
    assert [r for r in got['records']
            if r.startswith('[TOOL-CALL-REFUSED] get_data_by_key')] == got['records'], got
    assert len(got['records']) == 1, got


# ---------------------------------------------------------------------------
# T1: a refusal the tool raises reaches the model as refuse() text.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize('run_async', [False, True])
@pytest.mark.parametrize('tool_is_async', [False, True])
def test_a_raised_refusal_is_the_refuse_text_and_one_refused_record(
        executor, tool_log, run_async, tool_is_async):
    ToolRefused = _refused()
    if tool_is_async:
        @log_tool_execution
        async def ask_person(question: str) -> str:
            raise ToolRefused('ask_person', 'three questions are already waiting',
                              'wait for an answer', retry=RETRY_LATER)
    else:
        @log_tool_execution
        def ask_person(question: str) -> str:
            raise ToolRefused('ask_person', 'three questions are already waiting',
                              'wait for an answer', retry=RETRY_LATER)
    if tool_is_async and not run_async:
        pytest.skip('autogen runs a coroutine tool only on its async path')
    reply = _executed(executor, {'ask_person': ask_person}, 'ask_person',
                      '{"question": "Which day?"}', run_async=run_async)
    assert reply == refuse('ask_person', 'three questions are already waiting',
                           'wait for an answer', retry=RETRY_LATER), reply
    assert tool_reply_failed(reply), reply
    records = _failure_records(tool_log, 'ask_person')
    assert len(records) == 1, tool_log
    assert records[0].startswith('[TOOL-CALL-REFUSED] ask_person'), records


def test_a_tool_that_returns_is_logged_success_as_before(executor, tool_log):
    @log_tool_execution
    def get_item(id: str) -> str:
        return 'item ' + id

    assert _executed(executor, {'get_item': get_item}, 'get_item',
                     '{"id": "7"}') == 'item 7'
    records = _failure_records(tool_log, 'get_item')
    assert len(records) == 1 and records[0].startswith('TOOL EXECUTION SUCCESS'), records


# ---------------------------------------------------------------------------
# T2: an API error is rendered once, masked, with one ERROR record.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize('wrapped', [True, False])
def test_an_api_error_is_masked_and_logged_once(executor, tool_log, monkeypatch, wrapped):
    monkeypatch.setattr(tl, 'credential_vault', lambda: _Vault())

    def place_order(item: str) -> str:
        raise RuntimeError(f'the shop refused key {SECRET}')
    tool = log_tool_execution(place_order) if wrapped else place_order
    reply = _executed(executor, {'place_order': tool}, 'place_order',
                      '{"item": "rice"}')
    assert SECRET not in reply, reply
    assert reply.startswith('Error: the place_order call could not be done: it '
                            f'raised RuntimeError: the shop refused key {ALIAS}.'), reply
    assert TELL_THE_PERSON in reply, reply
    assert tool_reply_failed(reply), reply
    records = _failure_records(tool_log, 'place_order')
    assert len(records) == 1, tool_log
    assert re.match(r'TOOL EXECUTION ERROR: (\S+)', records[0]).group(1) == 'place_order'
    assert 'Traceback' in records[0], records[0]
    assert SECRET not in '\n'.join(tool_log)


# ---------------------------------------------------------------------------
# T3: the LangChain path gives the same text, and one record.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize('make', [
    lambda: _refused()('search_crm', 'no CRM is connected on this machine',
                       'connect one in the CRM settings', retry=RETRY_NEVER),
    lambda: RuntimeError('the CRM answered HTTP 502: ' + 'x' * 400),
])
def test_the_langchain_path_answers_as_the_executor_does(executor, tool_log, make):
    def search_crm(query: str) -> str:
        raise make()

    plain = log_tool_execution(search_crm, name='search_crm', plain_errors=True)('acme')
    autogen = _executed(executor, {'search_crm': search_crm}, 'search_crm',
                        '{"query": "acme"}')
    assert plain == autogen == tl.refusal_for('search_crm', make()), plain
    assert tool_reply_failed(plain), plain
    assert "encountered an error" not in plain
    # Both calls, one record each.
    assert len(_failure_records(tool_log, 'search_crm')) == 2, tool_log


# ---------------------------------------------------------------------------
# T4: a JSON tool's refusal keeps its whole reply.
# ---------------------------------------------------------------------------
def test_a_json_refusal_keeps_the_tools_own_note_word_for_word():
    ToolRefused = _refused()
    reply = {'answered': False, 'refused': 'ask_in_the_chat', 'status': 'refused',
             NOTE_KEY: "Not sent: on the person's own turn a question goes in "
                       "the chat, not on a card."}
    refused = ToolRefused('ask_person', 'the card was not sent',
                          'ask in the chat', fields=reply)
    assert str(refused) == json.dumps(reply)
    assert TELL_THE_PERSON not in str(refused)
    assert tool_reply_failed(str(refused))


def test_a_json_refusal_with_no_note_gets_the_refuse_sentence():
    ToolRefused = _refused()
    whole = {'success': False, 'platform': 'reddit', 'content': 'my post',
             'refused': 'consent_required',
             'liquid_ui': {'type': 'consent_prompt', 'scope': 'web_research:reddit'}}
    refused = ToolRefused('Search_Platform', 'reading reddit needs your consent',
                          'grant it on the card now showing', retry=RETRY_NEVER,
                          fields=whole)
    out = json.loads(str(refused))
    for key, value in whole.items():
        assert out[key] == value, key
    assert out['status'] == 'refused' and out['retry'] == RETRY_NEVER
    assert out[NOTE_KEY] == refuse('Search_Platform', 'reading reddit needs your consent',
                                   'grant it on the card now showing', retry=RETRY_NEVER)
    assert tool_reply_failed(str(refused))


# person_ask's own refusals, raised with their words unchanged (T4), are
# tested through its real tool in test_an_own_reuse_turn_asks_in_the_chat.py
# and test_person_ask.py.


# ---------------------------------------------------------------------------
# One rule reads a refusal a dispatcher returned (owner-approved G2).
# ---------------------------------------------------------------------------
def test_raise_if_refused_raises_a_refused_result_and_keeps_it():
    from core.tool_refusal import raise_if_refused, refusal_fields
    result = dict({'success': False, 'error': 'consent required',
                   'liquid_ui': {'type': 'consent_prompt'}},
                  **refusal_fields('Search_Platform', 'consent_required',
                                   'reading reddit needs your consent',
                                   'grant it on the card now showing',
                                   retry=RETRY_NEVER))
    with pytest.raises(_refused()) as raised:
        raise_if_refused('Search_Platform', result)
    assert json.loads(str(raised.value)) == result
    # A result that is not refused is the tool's answer.
    assert raise_if_refused('Search_Platform', {'success': True, 'markdown': 'x'}) is None


# ---------------------------------------------------------------------------
# T5: MCP and service HTTP failures are failed calls.
# ---------------------------------------------------------------------------
class _Response:
    def __init__(self, status_code, body=None, text=''):
        self.status_code, self._body, self.text = status_code, body, text

    def json(self):
        if self._body is None:
            raise ValueError('no json')
        return self._body


def test_an_mcp_http_500_is_a_failed_call(monkeypatch):
    """The real sandbox (localhost allowed, no allowlist set) and a server
    answering 500: the agent's call fails; the connector's own dict, which
    tests/unit/test_mcp_integration.py pins, is unchanged."""
    from integrations.mcp import mcp_integration
    monkeypatch.delenv('MCP_ALLOWED_SERVERS', raising=False)
    registry = mcp_integration.MCPToolRegistry()
    conn = mcp_integration.MCPServerConnector('srv', 'http://localhost:9000')
    conn.connected = True                 # no network connect()
    registry.servers['srv'] = conn
    registry.tools['srv_read'] = ('srv', {'name': 'read'})
    monkeypatch.setattr(mcp_integration, 'pooled_post',
                        lambda *a, **k: _Response(500, text='boom leaked-token'))
    func = registry.create_tool_function('srv_read')
    with pytest.raises(_refused()) as raised:
        func(q='hello')
    reply = tl.refusal_for('srv_read', raised.value)
    assert tool_reply_failed(reply), reply
    assert 'HTTP 500' in reply and 'boom' not in reply, reply
    assert conn.execute_tool('read', {'q': 'hello'}) == {
        'success': False, 'error': 'HTTP 500'}


def test_an_mcp_answer_is_returned_as_before(monkeypatch):
    from integrations.mcp import mcp_integration
    monkeypatch.delenv('MCP_ALLOWED_SERVERS', raising=False)
    registry = mcp_integration.MCPToolRegistry()
    conn = mcp_integration.MCPServerConnector('srv', 'http://localhost:9000')
    conn.connected = True
    registry.servers['srv'] = conn
    registry.tools['srv_read'] = ('srv', {'name': 'read'})
    monkeypatch.setattr(mcp_integration, 'pooled_post',
                        lambda *a, **k: _Response(200, {'result': 'three rows'}))
    assert json.loads(registry.create_tool_function('srv_read')(q='hello')) == {
        'result': 'three rows'}


def test_hart_mcp_execute_prints_what_was_wrong_and_the_fix(monkeypatch):
    """`hart mcp execute` calls the tool function directly, with no
    executor: a raised refusal is its error, problem and fix, exit 1."""
    from click.testing import CliRunner
    from core.tool_refusal import ToolRefused
    from hartos.hart_cli import hart
    from integrations.mcp import mcp_integration

    def refusing(**_kw):
        raise ToolRefused('srv_read', 'the MCP server srv is not connected '
                          'on this machine', 'Connect it in the MCP settings')
    monkeypatch.setattr(mcp_integration.MCPToolRegistry,
                        'create_tool_function', lambda self, name: refusing)
    out = CliRunner().invoke(hart, ['--json', 'mcp', 'execute', 'srv_read', '{}'])
    assert out.exit_code == 1, out.output
    assert json.loads(out.output) == {'error': (
        'the MCP server srv is not connected on this machine. Connect it in '
        'the MCP settings')}


def _service_executor(monkeypatch, response):
    from integrations.service_tools import registry as service_registry
    import core.http_pool as http_pool
    monkeypatch.setattr(http_pool, 'pooled_post', lambda *a, **k: response)
    registry = service_registry.ServiceToolRegistry(config_file='unused.json')
    registry._tools['seo_audit'] = service_registry.ServiceToolInfo(
        name='seo_audit', description='audit', base_url='http://127.0.0.1:9',
        endpoints={'score': {'path': '/score', 'method': 'POST',
                             'description': 'score a page'}})
    return registry.create_endpoint_function('seo_audit', 'score')


def test_a_service_tool_http_500_is_a_failed_call(monkeypatch):
    func = _service_executor(monkeypatch, _Response(500, text='upstream down'))
    with pytest.raises(_refused()) as raised:
        func(url='https://example.org')
    reply = tl.refusal_for(func.__name__, raised.value)
    assert tool_reply_failed(reply), reply
    assert 'HTTP 500' in reply, reply


def test_a_service_tool_answer_is_returned_as_before(monkeypatch):
    func = _service_executor(monkeypatch, _Response(200, {'score': 91}))
    assert json.loads(func(url='https://example.org')) == {'score': 91}


# ---------------------------------------------------------------------------
# T8: a refusal must say what was wrong and how to fix it.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize('problem,fix', [('', 'call get_user_id first'),
                                         ('the id is missing', '   '),
                                         ('the id is missing', None)])
def test_a_refusal_without_a_problem_or_a_fix_is_not_built(problem, fix):
    with pytest.raises(ValueError):
        _refused()('get_user_id', problem, fix)


def test_a_refusal_with_an_unknown_retry_is_not_built():
    with pytest.raises(ValueError):
        _refused()('get_user_id', 'the id is missing', 'call get_user_id first',
                   retry='maybe')


def test_the_demonstration_refusal_is_a_tool_refusal_that_keeps_its_retry():
    from integrations.vlm.demo_session import DemoRefused
    refused = DemoRefused('a recording is only built for Windows so far',
                          'tell the agent the steps in words')
    assert isinstance(refused, _refused())
    assert (refused.problem, refused.fix) == (
        'a recording is only built for Windows so far',
        'tell the agent the steps in words')
    assert str(refused) == refuse('start_demonstration',
                                  'a recording is only built for Windows so far',
                                  'tell the agent the steps in words',
                                  retry=RETRY_LATER)


def test_the_searchs_own_except_does_not_swallow_its_refusal(monkeypatch):
    """hartos.helper.top5_results raises the search refusal inside the try
    whose own `except Exception` falls back to crawling links.  Caught
    there, the refusal became that fallback's [] (no links, no word of
    what happened).  It reaches the caller whole."""
    import types
    import hartos.helper as helper
    from core.constants import is_empty_search_result
    monkeypatch.setattr(helper, 'current_app',
                        types.SimpleNamespace(logger=logging.getLogger('t')))
    monkeypatch.setattr(helper, '_keyless_top5', lambda q: [])
    monkeypatch.setattr(helper, 'search', None)
    with pytest.raises(_refused()) as raised:
        helper.top5_results('speech therapy apps for children')
    reply = str(raised.value)
    assert reply.startswith('Error: the google_search call could not be done: '), reply
    assert is_empty_search_result(reply), reply


def test_after_fix_is_the_default_retry():
    refused = _refused()('get_data_by_key', 'no value is stored under teach.1',
                         'call get_saved_keys first')
    assert str(refused) == refuse('get_data_by_key', 'no value is stored under teach.1',
                                  'call get_saved_keys first', retry=RETRY_AFTER_FIX)
