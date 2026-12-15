"""A timed job's run is sent a tool list that fits the model's window.

LIVE (2026-11-30 00:07 IST, desktop, agent 358 "Daily News Channel"): the
build-end review of its timed job (job-review-358) was refused by the local
llama-server with HTTP 400.  frozen_debug: "wire-trim: the TOOL SCHEMA alone
is 10161 tokens against an n_ctx of 12288 (63 tool(s))".  The time group's
Helper is handed the whole closure list plus the channel tools
(create_time_agents, reuse_recipe.create_agents_for_user), and nothing fits
it to the window the way the main legs are fitted (fit_schema_to_ctx).  The
person was told the job "hit an error".

These build the real groups (CREATE's create_time_agents, REUSE's
create_agents_for_user) on a pinned window and read the Helper seats'
schema: it fits, it keeps the tool the job's step names and the send tool,
it carries request_tools, and a tool left off the schema still runs.
"""
import json

import pytest

from tests.unit.test_create_loop_end_to_end import (  # noqa: F401  (fixture)
    ACTIONS, PROMPT_ID, UP, USER_ID, create_env)

#: A channel tool both time legs register LAST (register_channel_tools runs
#: after the closures), outside MAIN_LEG_CORE_TOOLS: on this window the fit
#: leaves it off unless the step's words name it (rv_782d F2: a closure
#: registered early survived with no protection, so pinned nothing).
NAMED = 'send_install_link'
JOB_STEP = f"Send the app's install link to the person's phone with {NAMED}"
N_CTX = 8192
#: Three requests in a row; on this window the first ('validate json
#: response') took NAMED off when the kept set was not recorded on the
#: Helper (rv_782d F1; measured on 782d2f0fd's code, rv_200c N2).
REQUESTS = ('validate json response', 'list my upcoming meetings',
            'post to a telegram channel')


def _names(agent):
    return {((t or {}).get('function') or {}).get('name')
            for t in (agent.llm_config or {}).get('tools') or []}


def _tokens(agent):
    from core.llm_outbound_logger import _schema_tokens
    return _schema_tokens({'tools': agent.llm_config['tools']})


@pytest.fixture
def local_window(monkeypatch):
    """The live window pinned to N_CTX on the local llama-server, as the
    desktop runs it; returns the room a schema may take there."""
    import core.agent_tool_menu as menu
    import core.llm_outbound_logger as wire
    monkeypatch.setattr(wire, '_get_budget_per_slot', lambda: N_CTX)
    monkeypatch.setattr(menu, '_hosted_turn_models', lambda agent: None)
    return wire.schema_token_room()


def _assert_fitted(helper, executor, room):
    assert _tokens(helper) <= room, (
        f'the Helper was sent {_tokens(helper)} schema tokens past the '
        f'{room} the {N_CTX} window leaves: the llama-server refuses it')
    names = _names(helper)
    assert 'send_message_to_user' in names
    assert 'request_tools' in names, (
        'a tool left off the schema could not be asked back')
    left_off = set(executor._function_map) - names
    assert left_off, 'nothing was left off: the fixture must start over the room'
    assert all(callable(executor._function_map[n]) for n in left_off)


def test_the_time_group_a_build_makes_fits_the_window(
        create_env, local_window, monkeypatch):
    env = create_env
    actions = [{'action_id': 1, 'action': JOB_STEP, 'persona': 'Researcher'}]
    monkeypatch.setitem(env.cr.final_recipe, PROMPT_ID, {'actions': actions})
    monkeypatch.setitem(env.cr.time_actions, UP, None)
    with env.app.app_context():
        agents = env.cr.create_time_agents(USER_ID, PROMPT_ID, 'Researcher', '',
                                           actions)
    helper, executor = agents['helper1'], agents['time_agent']
    _assert_fitted(helper, executor, local_window)
    assert NAMED in _names(helper), (
        'the tool the job step names was left off its own run')
    for need in REQUESTS:
        executor._function_map['request_tools'](need)
        assert NAMED in _names(helper), (
            f'request_tools({need!r}) took the job step\'s own tool off')
        assert _tokens(helper) <= local_window


@pytest.fixture
def reuse_built(create_env, monkeypatch):
    """REUSE's real agents for a saved flow whose action 1 names NAMED."""
    env = create_env
    import hartos.reuse_recipe as rr
    monkeypatch.setattr(rr, 'PROMPTS_DIR', str(env.prompts))
    monkeypatch.setattr(rr, 'HAS_SIMPLEMEM', False)
    for name in ('user_tasks', 'recipes', 'final_recipe', 'request_id_list',
                 'user_agents', 'time_actions', 'user_ledgers'):
        obj = getattr(rr, name, None)
        if obj is not None and hasattr(obj, '_loader'):
            monkeypatch.setattr(obj, '_loader', None)
        if obj is not None and hasattr(obj, 'clear'):
            obj.clear()
    if getattr(rr, 'get_production_backend', None) is not None:
        from agent_ledger.backends import InMemoryBackend
        monkeypatch.setattr(rr, 'get_production_backend',
                            lambda *a, **k: InMemoryBackend())
    texts = [JOB_STEP] + list(ACTIONS[1:])
    (env.prompts / f'{PROMPT_ID}_0_recipe.json').write_text(json.dumps({
        'status': 'done', 'actions': [
            {'action_id': i, 'action': text, 'persona': 'Researcher',
             'can_perform_without_user_input': 'yes',
             'recipe': [{'steps': 'authored step %d' % i}]}
            for i, text in enumerate(texts, 1)]}), encoding='utf-8')
    return env, rr


def test_the_time_and_camera_groups_a_session_makes_fit_the_window(
        reuse_built, local_window):
    env, rr = reuse_built
    with env.app.app_context():
        built = rr.create_agents_for_user(USER_ID, PROMPT_ID)
    time_agent, time_group = built[6], built[8]
    helper1 = next(a for a in time_group.agents
                   if a is not time_agent and _names(a))
    _assert_fitted(helper1, time_agent, local_window)
    assert NAMED in _names(helper1), (
        'the tool the job step names was left off the time run')
    visual = built[11]
    _assert_fitted(visual['helper2'], visual['visual_agent'], local_window)
