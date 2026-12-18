"""A proposed tool call goes to the agent that holds the function, whatever
name the text beside it mentions.

Live 29 Nov 2026 01:59 IST (News Channel, request 1795897741): the model
wrote "I'll need to ask @Helper to crawl that RSS feed." and, in the same
message, called get_user_id.  The speaker rule checked mentions first, so
the call went to Helper, who does not hold get_user_id: "Error: Function
get_user_id not found".  The next call, ask_person with no text, ran on the
Assistant; the one after it, ask_person with "@Helper" in the text, was
"not found" again.  Four requests of the turn were lost before the first
crawl.

The selector is a closure, so this compiles the real nested function out of
reuse_recipe.py, as test_reuse_helper_turn_routing does.
"""
import ast
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

SRC = os.path.join(os.path.dirname(__file__), '..', '..', 'hartos', 'reuse_recipe.py')


def _main_group_selector(src):
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.FunctionDef) and node.name == 'state_transition':
            body = ast.get_source_segment(src, node)
            if body and '_agent_that_executes(' in body and 'verify' in body:
                return node
    raise AssertionError('main-group state_transition not found')


class _Agent:
    def __init__(self, name, holds=()):
        self.name = name
        self._holds = set(holds)

    def can_execute_function(self, names):
        names = [names] if isinstance(names, str) else list(names)
        return all(n in self._holds for n in names)


@pytest.fixture()
def route():
    import importlib
    rr = importlib.import_module('hartos.reuse_recipe')
    agents = {
        'Assistant': _Agent('Assistant', holds={'get_user_id', 'ask_person'}),
        'Helper': _Agent('Helper', holds={'google_search'}),
        'Executor': _Agent('Executor'),
        'StatusVerifier': _Agent('StatusVerifier'),
        'ChatInstructor': _Agent('ChatInstructor'),
    }
    src = open(SRC, encoding='utf-8').read()
    app = MagicMock()
    ns = {
        'user_id': 'u1', 'prompt_id': 'p1', 'user_prompt': 'u1_p1',
        'request_id_list': {'u1_p1': 'r1'},
        'assistant': agents['Assistant'], 'helper': agents['Helper'],
        'executor': agents['Executor'], 'verify': agents['StatusVerifier'],
        'chat_instructor': agents['ChatInstructor'],
        'current_app': app,
        '_agent_that_executes': rr._agent_that_executes,      # the real rule
        # The last hop asks whether the tail is a tool's result before it
        # reads anything else (a question already out ends the round there).
        '_reuse_is_tool_result': rr._reuse_is_tool_result,
        'retrieve_json': lambda text: None,
        'user_tasks': {'u1_p1': SimpleNamespace(current_action=1)},
        'individual_recipe': [],
        'publish_intermediate_thoughts_to_user': MagicMock(),
        '_reuse_speaker_says_to_user': MagicMock(),
        're': __import__('re'),
        'traceback': __import__('traceback'),
        'helper_fun': importlib.import_module('hartos.helper'),
    }
    exec(compile(ast.Module(body=[_main_group_selector(src)], type_ignores=[]),
                 SRC, 'exec'), ns)
    select = ns['state_transition']

    def run(content, call=None):
        message = {'role': 'assistant', 'name': 'Assistant', 'content': content}
        if call:
            message['tool_calls'] = [{
                'id': 'c1', 'type': 'function',
                'function': {'name': call, 'arguments': '{}'}}]
        group = SimpleNamespace(
            messages=[{'role': 'user', 'content': 'news please'}, message],
            agents=list(agents.values()))
        return select(agents['Assistant'], group)
    run.agents = agents
    run.log = app.logger
    return run


def test_a_call_with_a_helper_mention_goes_to_the_agent_that_holds_it(route):
    nxt = route("I'll need to ask @Helper to crawl that RSS feed.\n\n",
                call='get_user_id')
    assert nxt is route.agents['Assistant']


def test_the_second_live_shape_too(route):
    nxt = route('Let me ask @Helper to crawl the BBC World RSS feed for me.',
                call='ask_person')
    assert nxt is route.agents['Assistant']


def test_a_call_with_no_text_at_all_is_routed_not_crashed(route):
    assert route(None, call='ask_person') is route.agents['Assistant']
    route.log.error.assert_not_called()


def test_no_text_and_a_call_nobody_holds_does_not_raise_either(route):
    """It fell to the selector's except ("Error in state_transition") and
    came back as the Assistant by accident (review of fc288c876)."""
    route(None, call='no_such_tool')
    route.log.error.assert_not_called()


def test_a_call_the_helper_holds_still_goes_to_the_helper(route):
    assert route('@StatusVerifier please check', call='google_search') \
        is route.agents['Helper']


def test_a_mention_with_no_call_still_decides(route):
    assert route('@Helper please fetch the feed') is route.agents['Helper']
    assert route('@StatusVerifier verify action 1') \
        is route.agents['StatusVerifier']


def test_a_call_nobody_holds_falls_back_to_the_mention(route):
    assert route('@Helper do it', call='no_such_tool') is route.agents['Helper']
