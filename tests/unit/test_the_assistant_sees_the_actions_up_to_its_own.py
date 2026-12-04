"""At action N the Assistant's Actions list holds actions 1..N, not the ones
after it.  The Helper, Executor and time_agent keep the whole list.

WHAT WENT WRONG (#322, desktop, 2026-12-02, speech agent 95568353503, REUSE,
flow 0)
  Action 4 is "send_message_to_user: If child_name, home_language, or
  known_words are missing, ask the parent for them ... save each".  Action 5
  is "send_message_to_user: Send a chat message in home_language greeting
  the child by name once."  At action 4 all three values were already in
  memory, so the right turn is a short note and no tool call.  The 4B called
  send_message_to_user instead: it greeted "Hello Zoey!" or summed up and
  asked "shall I proceed", which is action 5's work done early.  Five runs an
  arm: with the Actions list as it was, 0-1 of 5 right; with the list left
  out of the system prompt, 3 of 5.  Changing the wording or the status did
  nothing.

THE RULE
  The recipe section was already narrowed to the current action
  (_narrow_assistant_to_current_action).  The Actions list above it now
  follows the same ledger field: the Assistant sees the plan up to the
  action it is on, so a later action's work is not in front of it.  The
  list grows again as the ledger advances.

    python -m pytest tests/unit/test_the_assistant_sees_the_actions_up_to_its_own.py -q
"""
import ast
import json

from tests.unit.test_create_loop_end_to_end import (  # noqa: F401  (fixture)
    PROMPT_ID, UP, USER_ID, create_env)
from tests.unit.test_the_actions_list_carries_no_creation_values import (  # noqa: F401
    _actions_section, _build, idle_desktop)

_GREET = ("send_message_to_user: Send a chat message in home_language "
          "greeting the child by name once.")
_TITLES = [
    'get_data_by_key: child_name',
    'get_data_by_key: home_language',
    'get_data_by_key: known_words',
    ("send_message_to_user: If child_name, home_language, or known_words are "
     "missing, ask the parent for them in English and save each with "
     "save_data_in_memory."),
    _GREET,
    ("send_message_to_user: Send a chat message in home_language calling "
     "the child's name and wait for a sound, word or look."),
]


def _built(env, monkeypatch):
    rr, built = _build(env, monkeypatch)
    # chat_agent stores the built agents this way (reuse_recipe.py, the
    # user_agents[user_prompt] = create_agents_for_user(...) lines).
    rr.user_agents[UP] = built
    return rr, built


def _write_flow(env):
    actions = [{
        'action_id': i, 'action': title, 'persona': 'Researcher',
        'can_perform_without_user_input': 'yes',
        'actions_this_action_depends_on': [i - 1] if i > 1 else [],
        'recipe': [{'steps': title, 'tool_name': title.split(':', 1)[0]}]}
        for i, title in enumerate(_TITLES, start=1)]
    (env.prompts / f'{PROMPT_ID}_0_recipe.json').write_text(
        json.dumps({'status': 'done', 'actions': actions}), encoding='utf-8')


def _seat(built, name):
    for item in built:
        for agent in [item] + list(getattr(item, 'agents', None) or []):
            if (getattr(agent, 'name', None) == name
                    and 'actionsStart' in (getattr(agent, 'system_message', '') or '')):
                return agent
    raise AssertionError(f'no {name} seat with an Actions list')


def _ids(system):
    return [a['action_id'] for a in ast.literal_eval(_actions_section(system))]


def _clean(rr):
    rr.user_agents.pop(UP, None)
    rr.request_id_list.pop(UP, None)


def test_at_action_4_the_assistant_is_shown_actions_1_to_4(create_env, monkeypatch):
    _write_flow(create_env)
    rr, built = _built(create_env, monkeypatch)
    try:
        assistant, helper = _seat(built, 'Assistant'), _seat(built, 'Helper')
        rr.user_tasks[UP].current_action = 4
        rr._narrow_assistant_to_current_action(UP)
        assert _ids(assistant.system_message) == [1, 2, 3, 4], (
            "at action 4 the Assistant was shown a later action: the 4B did "
            "action 5's greeting at action 4")
        assert _GREET not in _actions_section(assistant.system_message)
        assert _ids(helper.system_message) == [1, 2, 3, 4, 5, 6]
        assert _GREET in _actions_section(helper.system_message)
    finally:
        _clean(rr)


def test_the_list_grows_again_when_the_ledger_advances(create_env, monkeypatch):
    """The second narrow starts from a prompt already cut to 1..4; it must
    take the list from the whole plan, or the agent stays shown 1..4."""
    _write_flow(create_env)
    rr, built = _built(create_env, monkeypatch)
    try:
        assistant = _seat(built, 'Assistant')
        rr.user_tasks[UP].current_action = 4
        rr._narrow_assistant_to_current_action(UP)
        rr.user_tasks[UP].current_action = 5          # _advance_reuse_action
        assert rr._narrow_assistant_to_current_action(UP) is True
        assert _ids(assistant.system_message) == [1, 2, 3, 4, 5]
    finally:
        _clean(rr)


def test_one_trim_cuts_the_recipe_and_the_actions_list():
    """Owner 12-02 (D6): the system prompt's trims live in one place.  The
    same call cuts the recipe section to the action and, given the whole
    list, the Actions list to 1..action; the list is cut whether or not the
    action has a recipe entry."""
    from hartos.reuse_recipe import _recipe_section_for_action
    shown = [{'action_id': i, 'action': t} for i, t in enumerate(_TITLES, 1)]
    recipe = [{'action_id': i, 'recipe': [{'steps': t}]}
              for i, t in enumerate(_TITLES, 1)]
    system = ('Actions: <actionsStart>' + str(shown) + '<actionEnd>\n'
              'Recipe: <recipeStart><generalized_functionsStart>' + str(recipe)
              + '<generalized_functionsEnd><recipeEnd>')
    out = _recipe_section_for_action(system, recipe, 4, actions_shown=shown)
    assert _ids(out) == [1, 2, 3, 4]
    kept = out.split('<generalized_functionsStart>', 1)[1].split(
        '<generalized_functionsEnd>', 1)[0]
    assert [r['action_id'] for r in ast.literal_eval(kept)] == [4]
    assert _ids(_recipe_section_for_action(system, [], 4, actions_shown=shown)) == [1, 2, 3, 4]
