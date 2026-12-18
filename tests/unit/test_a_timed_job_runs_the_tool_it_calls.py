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

The agents are the REAL reuse_recipe.create_agents_for_user build from the
shared reuse_agents fixture (time_agent is offered the news tools whatever
the recipe names).  The selector is the one the build put on the timer group.

    python -m pytest tests/unit/test_a_timed_job_runs_the_tool_it_calls.py -q -p no:cacheprovider
"""
import json
import types

from core.agent_tool_menu import helper_tool_names
from tests.unit.test_create_loop_end_to_end import (  # noqa: F401  (fixture)
    USER_ID, create_env)
from tests.unit.test_reuse_scheduler_stays_gated import (  # noqa: F401  (fixture)
    reuse_agents)

# The tool the live job called; register_news_tools offers it to time_agent.
TOOL = 'fetch_news_feeds'
ARGS = json.dumps({'feed_urls': 'http://feeds.bbci.co.uk/news/world/rss.xml',
                   'max_items': 5})
# The order create_agents_for_user returns its agents in.
TIME_AGENT, GROUP_CHAT_1 = 6, 8


def _next_speaker(reuse_agents, last_message):
    """Ask the timer group's own selector who speaks after time_agent's
    ``last_message``.

    The selector reads only the group's messages and agents, so the group is
    given as those two: the real group's message list is wrapped with the
    history write-back, which this question has no need to touch.
    """
    env, _rr, built = reuse_agents[:3]
    time_agent, group = built[TIME_AGENT], built[GROUP_CHAT_1]
    # The live shape: the timer agent itself is offered the news tool.
    assert TOOL in helper_tool_names(time_agent), sorted(
        helper_tool_names(time_agent))
    state = types.SimpleNamespace(
        agents=group.agents,
        messages=[{'role': 'user', 'name': f'user_proxy_{USER_ID}',
                   'content': 'Run the daily news job'},
                  dict(last_message, name=time_agent.name)])
    with env.app.app_context():
        return group.speaker_selection_method(time_agent, state)


def test_the_timer_agents_call_goes_to_an_agent_that_runs_it(reuse_agents):
    # content '' is what autogen hands the selector for a call with no text
    # (groupchat turns None into ''), the shape of the 01:48 calls.
    nxt = _next_speaker(reuse_agents, {
        'role': 'assistant', 'content': '',
        'tool_calls': [{'id': 'AX7w', 'type': 'function',
                        'function': {'name': TOOL, 'arguments': ARGS}}]})
    assert nxt is not None and not isinstance(nxt, str), nxt
    assert nxt.can_execute_function([TOOL]), (
        f'the timer agent\'s {TOOL} call went to {nxt.name}, which cannot run '
        f'it, so the call is never executed')


def test_the_timer_agents_tool_result_goes_back_to_it(reuse_agents):
    """The call ran: its result goes back to the timer agent, which writes
    the answer from it.

    Live 16 Dec 2026 04:53 IST, installed build #52, a POST /time_agent for
    the Weather Buddy agent (request c450-198d09d937b2): time_agent called
    crawl4ai_crawl, ran it and got the page, and the selector then sent the
    RESULT to the StatusVerifier.  Autogen files a tool's result as role
    'tool' with tool_responses; the selector checked role 'function' only,
    so the result fell to "the timer agent's plain turn -> verify1".  The
    timer agent never wrote the answer, the run returned 'done', and
    nothing reached the person.
    """
    env, _rr, built = reuse_agents[:3]
    time_agent = built[TIME_AGENT]
    page = 'URL: https://wttr.in/Chennai?format=3\n\nChennai: +28C'
    nxt = _next_speaker(reuse_agents, {
        'role': 'tool', 'content': page,
        'tool_responses': [{'tool_call_id': 'AX7w', 'role': 'tool',
                            'content': page}]})
    assert nxt is time_agent, (
        f'the result of the timer agent\'s own call went to '
        f'{getattr(nxt, "name", nxt)}, so nobody writes the answer from it')


def test_the_timer_agents_plain_turn_is_still_judged(reuse_agents):
    """No call: the step's work is done, so the verifier judges it, as before."""
    nxt = _next_speaker(reuse_agents, {
        'role': 'assistant',
        'content': 'The BBC world feed lists three headlines today.'})
    assert getattr(nxt, 'name', None) == 'StatusVerifier', nxt
