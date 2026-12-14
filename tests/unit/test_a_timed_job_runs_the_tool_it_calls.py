"""A timed job's tool call goes to an agent that runs it, not to the verifier.

Live 14 Dec 2026 01:48 IST, installed build #48, agent 358 (news), the daily
timed job: the timer agent (time_agent) proposed fetch_news_feeds three times.
Each time the timer group's speaker rule (reuse_recipe state_transition1) sent
the call straight to the StatusVerifier, which judged it with "(none
recorded)" as the tool result.  Nothing ran, the step never finished, and
nothing reached the person.

The main REUSE group asks _agent_that_executes first: a custom speaker
selector returns before autogen's own func_call_filter, so the selector has
to send a call to the agent whose function map holds it.  The timer group
lost that rule when its "auto" fallback was removed (a07fba70c7) and never
got the main group's replacement.

The agents are the REAL reuse_recipe.create_agents_for_user build, with the
create-loop fixture's scripted, no-LLM, no-network patches, as
test_reuse_scheduler_stays_gated builds them.  The selector is the one the
build put on the timer group.

    python -m pytest tests/unit/test_a_timed_job_runs_the_tool_it_calls.py -q -p no:cacheprovider
"""
import json
import types
from unittest import mock

import pytest

from tests.unit.test_create_loop_end_to_end import (  # noqa: F401  (fixture)
    PROMPT_ID, UP, USER_ID, create_env)

# The tool the live job called; register_news_tools offers it to time_agent.
TOOL = 'fetch_news_feeds'
ARGS = json.dumps({'feed_urls': 'http://feeds.bbci.co.uk/news/world/rss.xml',
                   'max_items': 5})
# The order create_agents_for_user returns its agents in.
TIME_AGENT, GROUP_CHAT_1 = 6, 8


def _offered(agent):
    return {(e.get('function') or {}).get('name')
            for e in (agent.llm_config or {}).get('tools') or []}


@pytest.fixture
def timer(create_env, monkeypatch):
    """The timer group of a saved flow whose action fetches news feeds."""
    env = create_env
    import hartos.reuse_recipe as rr
    import core.llm_outbound_logger as lol
    from apscheduler.schedulers.background import BackgroundScheduler

    monkeypatch.setattr(rr, 'HAS_SIMPLEMEM', False)
    for name in ('user_tasks', 'recipes', 'final_recipe', 'request_id_list',
                 'user_agents', 'time_actions', 'user_ledgers'):
        cache = getattr(rr, name)
        if hasattr(cache, '_loader'):
            monkeypatch.setattr(cache, '_loader', None)
        cache.clear()
    if getattr(rr, 'get_production_backend', None) is not None:
        from agent_ledger.backends import InMemoryBackend
        monkeypatch.setattr(rr, 'get_production_backend',
                            lambda *a, **k: InMemoryBackend())
    # No llama-server here: the fit must not ask /props for its room.
    monkeypatch.setattr(lol, 'schema_token_room', lambda: 100_000)
    scheduler = mock.Mock(spec=BackgroundScheduler)
    scheduler.running = True
    monkeypatch.setattr(rr, 'scheduler', scheduler)
    (env.prompts / f'{PROMPT_ID}_0_recipe.json').write_text(json.dumps({
        'status': 'done', 'actions': [{
            'action_id': 1, 'action': 'Fetch the latest world news headlines',
            'persona': 'Researcher', 'can_perform_without_user_input': 'yes',
            'recipe': [{'steps': 'fetch the BBC world feed', 'tool_name': TOOL}]
        }]}), encoding='utf-8')

    with env.app.app_context():
        built = rr.create_agents_for_user(USER_ID, PROMPT_ID)
    rr.user_agents[UP] = built
    time_agent, group = built[TIME_AGENT], built[GROUP_CHAT_1]
    # The live shape: the timer agent itself is offered the news tool.
    assert TOOL in _offered(time_agent), sorted(_offered(time_agent))
    yield env, time_agent, group
    rr.user_agents.pop(UP, None)
    rr.request_id_list.pop(UP, None)


def _next_speaker(env, group, last_speaker, last_message):
    """Ask the timer group's own selector who speaks after ``last_message``.

    The selector reads only the group's messages and agents, so the group is
    given as those two: the real group's message list is wrapped with the
    history write-back, which this question has no need to touch.
    """
    state = types.SimpleNamespace(
        agents=group.agents,
        messages=[{'role': 'user', 'name': f'user_proxy_{USER_ID}',
                   'content': 'Run the daily news job'}, last_message])
    with env.app.app_context():
        return group.speaker_selection_method(last_speaker, state)


def test_the_timer_agents_call_goes_to_an_agent_that_runs_it(timer):
    env, time_agent, group = timer
    call = {'role': 'assistant', 'name': time_agent.name, 'content': '',
            'tool_calls': [{'id': 'AX7w', 'type': 'function',
                            'function': {'name': TOOL, 'arguments': ARGS}}]}
    nxt = _next_speaker(env, group, time_agent, call)
    assert nxt is not None and not isinstance(nxt, str), nxt
    assert nxt.can_execute_function([TOOL]), (
        f'the timer agent\'s {TOOL} call went to {nxt.name}, which cannot run '
        f'it, so the call is never executed')


def test_a_call_with_no_text_at_all_still_goes_to_an_agent_that_runs_it(timer):
    """A message that proposes a call can carry content None."""
    env, time_agent, group = timer
    call = {'role': 'assistant', 'name': time_agent.name, 'content': None,
            'tool_calls': [{'id': 'AX7w', 'type': 'function',
                            'function': {'name': TOOL, 'arguments': ARGS}}]}
    nxt = _next_speaker(env, group, time_agent, call)
    assert nxt is not None and not isinstance(nxt, str), nxt
    assert nxt.can_execute_function([TOOL]), nxt.name


def test_the_timer_agents_plain_turn_is_still_judged(timer):
    """No call: the step's work is done, so the verifier judges it, as before."""
    env, time_agent, group = timer
    turn = {'role': 'assistant', 'name': time_agent.name,
            'content': 'The BBC world feed lists three headlines today.'}
    nxt = _next_speaker(env, group, time_agent, turn)
    assert getattr(nxt, 'name', None) == 'StatusVerifier', nxt
