"""A REUSE seat's Actions list shows the flow's plan, not every action's steps.

WHAT WENT WRONG (desktop, 2026-12-01 12:26:35-12:27:53, agent 355, request
bf716210, llm_outbound.jsonl, source autogen.reuse)
  Every Assistant call went out with its system prompt cut in the middle by
  the wire's last trim: about 51,500 characters built, 23,151 kept,
  "[elided:186705ba2003 28415 chars of the system prompt]".  The cut took
  rules 8-16 (talking to the other agents, asking the StatusVerifier for the
  next action, can_perform_without_user_input) and the head of the Actions
  list.  What sat there was every action of the flow WITH its saved steps and
  metadata (flow 9: nine actions, 438 to 8,701 characters each).  The narrowed
  recipe section, the one that carries the current action's steps, was 486
  characters.  Owner 2026-12-01 (D6): the system prompt is never trimmed, and
  the KV cache is respected.

THE RULE
  The Actions list every seat is shown carries each action's plan: its id,
  title, persona, whether it runs without the person, what it depends on, its
  schedule and fallback.  It carries no step and no metadata.  The steps
  reach the model where they are needed: the current action's in the step
  message (_build_reuse_action_message) and the recipe section.  The list is
  then the same bytes whatever the steps hold.  The recipe the ledger runs is
  unchanged.

    python -m pytest tests/unit/test_the_actions_list_shows_the_plan_not_every_step.py -q --noconftest
"""
import ast
import json

from tests.unit.test_create_loop_end_to_end import (  # noqa: F401  (fixture)
    PROMPT_ID, UP, USER_ID, create_env)
from tests.unit.test_the_actions_list_carries_no_creation_values import (  # noqa: F401
    _actions_section, _build, _system_messages, idle_desktop)

_STEP_WORDS = 'crawl the clinic directory page and keep every therapist name'
_PLAN_KEYS = {'action_id', 'action', 'persona', 'can_perform_without_user_input'}


def _write_flow(env, n=4, step_chars=200):
    """A flow whose actions carry model-authored steps of ``step_chars``
    characters and a metadata block, as saved flows do."""
    actions = []
    for i in range(1, n + 1):
        actions.append({
            'action_id': i, 'action': f'Action {i}: find speech clinics, part {i}',
            'persona': 'Researcher', 'can_perform_without_user_input': 'yes',
            'actions_this_action_depends_on': [i - 1] if i > 1 else [],
            'fallback_action': 'tell the person what was found so far',
            'scheduled_tasks': [],
            'metadata': {'notes': 'm' * step_chars},
            'recipe': [{'steps': _STEP_WORDS + ' ' + ('y' * step_chars),
                        'tool_name': 'crawl4ai_crawl',
                        'generalized_functions': 'def crawl(url): ...'}]})
    (env.prompts / f'{PROMPT_ID}_0_recipe.json').write_text(
        json.dumps({'status': 'done', 'actions': actions}), encoding='utf-8')


def _clean(rr):
    rr.user_agents.pop(UP, None)
    rr.request_id_list.pop(UP, None)


def test_every_seat_is_shown_each_actions_plan_and_no_step(create_env, monkeypatch):
    _write_flow(create_env)
    rr, built = _build(create_env, monkeypatch)
    try:
        seats = _system_messages(built)
        assert seats, 'no seat prompt carries an Actions section'
        for system in seats:
            section = _actions_section(system)
            shown = ast.literal_eval(section)
            assert [a['action_id'] for a in shown] == [1, 2, 3, 4], shown
            for a in shown:
                assert _PLAN_KEYS <= set(a), a
                assert 'recipe' not in a and 'metadata' not in a, a
            assert _STEP_WORDS not in section, 'a step is in the Actions list'
            assert 'find speech clinics, part 3' in section
    finally:
        _clean(rr)


def test_the_actions_list_is_the_same_bytes_whatever_the_steps_hold(create_env, monkeypatch):
    """Agent 355's steps ran to 8,701 characters an action; the list every
    seat reads must not grow with them, or the prompt outgrows the model's
    room and the wire cuts it."""
    lists = []
    for size in (50, 8000):
        _write_flow(create_env, step_chars=size)
        rr, built = _build(create_env, monkeypatch)
        try:
            assistant = built[0]
            lists.append(_actions_section(assistant.system_message))
        finally:
            _clean(rr)
    assert lists[0] == lists[1]


def test_the_current_actions_steps_still_reach_the_model_in_the_step_message(
        create_env, monkeypatch):
    _write_flow(create_env)
    rr, built = _build(create_env, monkeypatch)
    try:
        with create_env.app.app_context():
            message = rr._build_reuse_action_message(UP, 2)
        assert 'Perform this action -> Action #2' in message
        assert _STEP_WORDS in message, message
    finally:
        _clean(rr)


def test_the_ledger_keeps_the_saved_steps(create_env, monkeypatch):
    _write_flow(create_env)
    rr, built = _build(create_env, monkeypatch)
    try:
        assert rr.recipes[UP]['actions'][0]['recipe'][0]['steps'].startswith(_STEP_WORDS)
    finally:
        _clean(rr)
