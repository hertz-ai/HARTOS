"""C5: the creating model marks an agent that must hear how speech sounds, in
any language, through the record's existing goal_tags.

Before this, an agent got the sounds (phones) only when its goal text held one
of phonetic_tool.PHONES_WORDS, which are English words, so a speech agent
described in Tamil never got them (owner 11-27: language-agnostic).  Neither
plan writer was ever shown a goal_tags field, so the creating model could not
choose one (scope_1202 C5).

The change is one field in both writers' shapes and one sentence, said once,
in plan_writer_tools(), which both writers get.  needs_phones already reads a
stored 'phonetic' tag, the saved record keeps a writer's goal_tags unchanged
(stamp_goal_tags), and the tag unlocks no tool family (rv_c5,
F:\\claude_scratch\\99c39a1e\\rv_c5.md).

    python -m pytest tests/unit/test_the_creating_model_can_mark_an_agent_phonetic.py -q --noconftest
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

#: "Help the child answer to their own name", in Tamil: no English word.
TAMIL_GOAL = 'குழந்தை தன் பெயருக்கு பதில் சொல்ல உதவு'
RULE = "HOW the person's speech sounds"


def _flat(text):
    # Whitespace collapsed: the prompts wrap their lines.
    return ' '.join(str(text).split())


def _writers():
    from hartos import gather_agentdetails as ga
    person, _ = ga.create_agents_for_user('u-c5-person')
    autonomous, _ = ga.create_agents_for_user(
        'u-c5-auto', autonomous=True, initial_description='Help a child say ball.')
    return {'person': _flat(person.system_message),
            'autonomous': _flat(autonomous.system_message)}


def test_both_plan_writers_have_goal_tags_in_the_record_they_write():
    words = _writers()
    assert '"goal_tags": []' in words['person'], words['person'][-2500:]
    assert '"goal_tags":[]' in words['autonomous'], words['autonomous'][-2500:]


def test_both_plan_writers_are_told_once_when_to_mark_it_phonetic():
    for name, words in _writers().items():
        assert words.count(RULE) == 1, (name, words.count(RULE))
        assert '["phonetic"]' in words, name


def test_a_stored_phonetic_tag_wants_phones_in_any_goal_language():
    from integrations.service_tools.phonetic_tool import needs_phones
    assert needs_phones(['phonetic'], TAMIL_GOAL) is True
    assert needs_phones(None, TAMIL_GOAL) is False


def test_the_saved_record_keeps_the_writers_goal_tags():
    from integrations.agent_engine.marketing_tools import stamp_goal_tags
    # None = the record is saved with its own goal_tags exactly as written.
    assert stamp_goal_tags([], ['phonetic']) is None


def test_the_phonetic_tag_unlocks_no_tool_family():
    from integrations.agent_engine.goal_manager import get_tool_tags
    assert get_tool_tags('phonetic') == []
