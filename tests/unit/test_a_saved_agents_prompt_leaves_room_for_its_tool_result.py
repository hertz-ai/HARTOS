"""A saved agent's instructions leave its tool result room on a small window.

LIVE (2026-12-22 10:32 IST, desktop, build #60, Weather Buddy): the weather
tool answered with 397 characters and the request that wrote the reply held
248 of them, the temperature gone; the person was told a made-up one.  The
window was 8,192 tokens and the agent's own instructions 3,772 of them.
Replayed with the live budget, the short form of the cultural block alone
brings the whole result back (248 -> 397 and 331 -> 984 characters).
Since then a cut that saves less than its own note costs is not made
(test_a_short_tool_result_is_not_cut_for_nothing.py), so beside the full
block the result is whole too and the instructions are cut instead.  With the
short form neither is.

These build REUSE's real agents, take the Assistant's real system prompt and
run the wire's real trim over a request of the live shape.
"""
import json

import pytest

from core.constants import ACTION_DISPATCH_PREFIX, ACTION_STEPS_SEPARATOR
from core.token_utils import count_tokens_for_text
from hartos.cultural_wisdom import (
    get_cultural_prompt, get_cultural_prompt_compact)
from tests.unit.test_a_timed_job_is_sent_tools_that_fit_its_window import (  # noqa: F401  (fixtures)
    ACTIONS, PROMPT_ID, USER_ID, create_env, reuse_built)

#: The live instructions' size, and what the live server billed past the
#: wire's own count (8,192 - 2,048 - 957 of tools - the 4,409 budget).
LIVE_PROMPT_TOKENS = 3772
LIVE_MARGIN = 778
#: 397 characters, the figure in the middle, where a cut takes it.
WEATHER = ('Chennai now. ' + 'Observed at the city station this morning. ' * 6
           + 'Temperature 27.4 C, humidity 81 percent. '
           + '06:00 26.1 C 84%, 09:00 28.3 C 77%, ' * 3)[:397]


def _prompt(reuse_built, monkeypatch, n_ctx, hosted=False):
    """The Assistant's system prompt on a window of ``n_ctx``, its recipe
    long enough for the full prompt to be the live one's size."""
    import core.llm_outbound_logger as wire
    env, rr = reuse_built
    monkeypatch.setattr(wire, '_get_budget_per_slot', lambda: n_ctx)
    monkeypatch.setattr(wire, '_turn_slot', lambda: n_ctx)
    base = 'https://api.example.com/v1' if hosted else 'http://127.0.0.1:8080/v1'
    monkeypatch.setattr(rr, 'config_list', [
        {'model': 'm', 'api_key': 'none', 'base_url': base}])
    # The prompt shows each action's own saved file, not the flow's recipe.
    (env.prompts / f'{PROMPT_ID}_0_1.json').write_text(json.dumps({
        'action_id': 1, 'action': ACTIONS[1], 'recipe': [
            {'steps': 'Look up the weather the person asked about. ' * FILLER}],
    }), encoding='utf-8')
    with env.app.app_context():
        return rr.create_agents_for_user(USER_ID, PROMPT_ID)[0].system_message


#: Repeats of the recipe line that bring the full prompt to the live size.
FILLER = 113


def _as_sent(system, monkeypatch):
    """The messages the wire sends for the live request around ``system``."""
    import core.llm_outbound_logger as wire
    monkeypatch.setattr(wire, '_measured_margin', lambda body, tokens: LIVE_MARGIN)
    tools = [{'type': 'function', 'function': {
        'name': f'tool_{i}', 'description': 'Reads one public page. ' * 31,
        'parameters': {'type': 'object', 'properties': {}}}} for i in range(5)]
    call = {'id': 'c1', 'type': 'function', 'function': {
        'name': 'tool_0', 'arguments': json.dumps({'url': 'x' * 200})}}
    body = {'model': 'm', 'max_tokens': 2048, 'tools': tools, 'messages': [
        {'role': 'system', 'content': system},
        {'role': 'user', 'content': 'What is the weather in Chennai? ' * 11},
        {'role': 'user', 'name': 'User',
         # A step's order: the trim keeps all of it before the steps.
         'content': f'{ACTION_DISPATCH_PREFIX}1:' + 'Fetch the weather for the city. ' * 31
                    + ACTION_STEPS_SEPARATOR + 'Ask for the city, then read it. ' * 9},
        {'role': 'assistant', 'name': 'Helper', 'content': 'Fetching the weather now. ' * 4, 'tool_calls': [call]},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': WEATHER},
        {'role': 'user', 'name': 'StatusVerifier', 'content': 'Report the result. ' * 33}]}
    return wire.ContextFit.trim_to_budget(body)[0]['messages']


def test_the_weather_the_tool_returned_reaches_the_model_whole(
        reuse_built, monkeypatch):
    system = _prompt(reuse_built, monkeypatch, 8192)
    whole = system.replace(get_cultural_prompt_compact(), get_cultural_prompt())
    # The live case: this size of prompt, and beside the result it is cut.
    assert abs(count_tokens_for_text(whole) - LIVE_PROMPT_TOKENS) < 40
    assert _as_sent(whole, monkeypatch)[0]['content'] != whole
    sent = _as_sent(system, monkeypatch)
    assert sent[0]['content'] == system
    assert next(m['content'] for m in sent if m['role'] == 'tool') == WEATHER


def test_only_the_cultural_block_changes_form(reuse_built, monkeypatch):
    system = _prompt(reuse_built, monkeypatch, 8192)
    assert get_cultural_prompt_compact() in system
    for kept in ('CURRENT DATE: today is', 'HELPER IS YOUR SUPERMAN',
                 '<recipeStart>', ACTIONS[1]):
        assert kept in system


@pytest.mark.parametrize('n_ctx, hosted', [(32768, False), (8192, True)])
def test_a_prompt_with_room_beside_it_keeps_the_full_text(
        reuse_built, monkeypatch, n_ctx, hosted):
    assert get_cultural_prompt() in _prompt(reuse_built, monkeypatch, n_ctx, hosted)
