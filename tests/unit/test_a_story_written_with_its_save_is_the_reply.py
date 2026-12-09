"""A story the agent writes and saves in one message reaches the person (#223).

Measured live 2026-12-08 22:42:37-22:43:30 IST on the installed build #37,
agent 362 Story Weaver, REUSE request msg_1796749957923_dugjm6, "Tell me a
very short bedtime story about a red kite, just two sentences."
(llm_outbound.jsonl calls 2 and 3; server.log 22:43:29 "[SYNTHESIS] the
action already wrote the answer ... picker=action"):

    Assistant   "Goodnight, dear friend. Let me weave a gentle tale for you.
                 <sing> Oh little kite, so bright and red, ... </sing> ..."
                + save_data_in_memory(key="bedtime_stories",
                                      value={"red_kite_story": <the sung lines>})
    tool        "Saved at bedtime_stories: {...}"
    Assistant   "Goodnight, dear friend. I've saved your bedtime story about
                 the red kite. Sleep well, ..."
    StatusVerifier {"status": "completed", ...}

The note after the save was the whole reply; the story never reached the
person (22:54 with an owl and 22:59 with a paper boat, the same).  Words that
ride a call are never an answer on their own (F1, build 69), so the story was
not a candidate and the action's newest answer, the note, was.

The rule (reuse_recipe._reuse_saved_answer, the save twin of
_reuse_sending_message_words): when the action's answer directly follows the
result of a call that only saves, and that call's message holds a value it
saved whole and more, the reply is the longer of those words and the answer,
a tie going to the answer (longest_answer).  A longer reply after the save
stays the reply (the speech agent's practice prompt after its note about the
names, request 1795337344 in logs-dev); a note that saves nothing it wrote is
never the reply (F1).

Drives the REAL seed builder and the REAL _reuse_synthesis_turn, as
test_a_turn_ending_on_a_tool_step_replies_with_the_written_step.py does.

    python -m pytest tests/unit/test_a_story_written_with_its_save_is_the_reply.py -q -p no:cacheprovider --noconftest
"""
import json
import os
import sys
import types
from unittest import mock

import pytest

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..')))

rr = pytest.importorskip('hartos.reuse_recipe')

from tests.unit.test_a_turn_ending_on_a_tool_step_replies_with_the_written_step import (  # noqa: E402
    _Agent, _Chat, _Manager, _Recorder, _Task, _verdict,
)

# The live step, verbatim.
STEP = ("text_generation: Generate a gentle, original bedtime story of "
        "approximately 200 words centered on the topic extracted from the "
        "user's latest message, ensuring no follow-up questions are included.")
WORDS = "Tell me a very short bedtime story about a red kite, just two sentences."
STEP_TOOLS = ['send_message_to_user', 'save_data_in_memory',
              'send_presynthesized_video_to_user']

# The Assistant's words on its save call (llm_outbound call 3, message 2).
STORY = ("Goodnight, dear friend. Let me weave a gentle tale for you.\n\n"
         "<sing>\nOh little kite, so bright and red,\nFlying through the "
         "starlit shed,\nWhere dreams take flight and shadows play,\nSleeping "
         "now the morning's away.\n</sing>\n\nGoodnight, dear friend. The "
         "story is complete.\n\nI'll save this interaction and prepare any "
         "follow-up actions.")
# The value it saved (llm_outbound call 2's tool call).
SAVED = {'red_kite_story': ("Oh little kite, so bright and red, Flying through "
                            "the starlit shed, Where dreams take flight and "
                            "shadows play, Sleeping now the morning's away.")}
# What it wrote after the save's result: the reply the person got.
NOTE = ("Goodnight, dear friend. I've saved your bedtime story about the red "
        "kite. Sleep well, and may your dreams be as bright as the red kite's "
        "flight.")


@pytest.fixture(autouse=True)
def _fresh_turn_starts(monkeypatch):
    monkeypatch.setattr(rr, '_reuse_turn_start', rr.TTLCache(
        ttl_seconds=7200, max_size=500, name='test_reuse_saved_answer'))


@pytest.fixture
def story_turn(monkeypatch):
    """The live session: one action, every action advanced, nothing
    outstanding, the seed the REAL producer built for this request."""
    monkeypatch.setattr(rr, 'current_app',
                        types.SimpleNamespace(logger=mock.MagicMock()))
    monkeypatch.setattr(rr, '_reuse_outstanding_tools', lambda *a, **k: [])

    def _make(up, step=STEP, words=WORDS):
        task = _Task([step])
        monkeypatch.setitem(rr.user_tasks, up, task)
        monkeypatch.setitem(rr.recipes, up, {'actions': [
            {'action': step, 'recipe': [{'steps': 'step 1', 'tool_name': ''}]}]})
        seed = rr._reuse_seed_message(up, words)
        task.current_action = 2
        return seed, [_Agent('Assistant', STEP_TOOLS)]
    return _make


def _words_on(call_id, words, calls):
    """An Assistant message whose words ride its calls: (name, arguments)."""
    return {'role': 'assistant', 'name': 'Assistant', 'content': words,
            'tool_calls': [{'id': f'{call_id}{n}', 'type': 'function',
                            'function': {'name': name,
                                         'arguments': json.dumps(args)}}
                           for n, (name, args) in enumerate(calls)]}


def _result(call_id, text):
    return {'role': 'tool', 'name': 'Helper', 'content': text,
            'tool_call_id': call_id,
            'tool_responses': [{'tool_call_id': call_id, 'role': 'tool',
                                'content': text}]}


def _answer(text):
    return {'role': 'user', 'name': 'Assistant', 'content': text}


def _run(up, seed, agents, *window):
    chat = _Chat([{'role': 'user', 'name': 'ChatInstructor', 'content': seed},
                  *window, _verdict(1)], agents)
    rr._reuse_synthesis_turn(up, chat, _Manager(), _Recorder())
    return chat


def test_the_story_written_with_its_save_is_the_reply(story_turn):
    """The live 22:43 shape: the story, not the note after its save."""
    up = 'saved_answer_live_2243'
    seed, agents = story_turn(up)
    chat = _run(up, seed, agents,
                _words_on('s', STORY, [('save_data_in_memory',
                                        {'key': 'bedtime_stories',
                                         'value': SAVED})]),
                _result('s0', 'Saved at bedtime_stories: ' + json.dumps(SAVED)),
                _answer(NOTE))
    reply = chat.messages[-1]
    # The words through the paragraph the save filed: what follows it
    # narrates the call ("I'll save this interaction ..."), never the reply.
    told = STORY[:STORY.index('</sing>') + len('</sing>')]
    assert reply.get('content') == told, f"delivered {reply.get('content')!r}"
    assert "I'll save this interaction" not in reply.get('content')
    # The copy carries no call, so the finaliser takes it as the answer.
    assert rr._reuse_message_is_user_answer(reply) is True
    lines = [str(c.args[0]) for c in rr.current_app.logger.info.call_args_list
             if c.args]
    assert any('already wrote the answer' in line and 'picker=saved' in line
               for line in lines), lines


def test_a_story_saved_as_a_json_string_is_still_the_reply(story_turn):
    """The model often passes the value as a JSON string; save_data_in_memory
    parses a '{' or '[' string (lifecycle_hooks._saved_leaves), so its story
    paragraph is the filed value all the same (review rv_R223_F1)."""
    up = 'saved_answer_json_string'
    seed, agents = story_turn(up)
    chat = _run(up, seed, agents,
                _words_on('s', STORY, [('save_data_in_memory',
                                        {'key': 'bedtime_stories',
                                         'value': json.dumps(SAVED)})]),
                _result('s0', 'Saved at bedtime_stories: ' + json.dumps(SAVED)),
                _answer(NOTE))
    reply = chat.messages[-1]
    told = STORY[:STORY.index('</sing>') + len('</sing>')]
    assert reply.get('content') == told, f"delivered {reply.get('content')!r}"


def test_a_longer_reply_after_a_save_of_quoted_values_stays_the_reply(story_turn):
    """logs-dev request 1795337344: a note about the names holds the values
    it saves (Amma, Appa), and the practice prompt after the save is longer.
    The prompt stays the reply (its prose; the live one also carried a status
    JSON tail)."""
    up = 'saved_answer_speech_names'
    seed, agents = story_turn(up, step='Ask the parent for the home Tamil names.',
                              words='Amma and Appa')
    note = ("Perfect! The parent has shared the information:\n- Mother's home "
            "Tamil name: **Amma**\n- Father's home Tamil name: **Appa**\n\nThey "
            "also mentioned they'll share photos later, so I'll note that for now.")
    practice = ("Great! I've recorded the names. Now let's begin the Tamil "
                "speech practice!\n\n**Let's start with the basics:**\n\nWould "
                "you like to practice saying:\n- \"Amma\" (mother) - pronounced "
                "\"Ah-mah\"\n- \"Appa\" (father) - pronounced \"Ah-pah\"\n\nOr "
                "would you like to try something else today? You can say the "
                "word with me, and I'll listen and give you gentle feedback.\n\n"
                "What would you like to practice first?")
    assert len(practice) > len(note)
    names = {'mother': 'Amma', 'father': 'Appa'}
    chat = _run(up, seed, agents,
                _words_on('f', note, [('save_data_in_memory',
                                       {'key': 'family_names', 'value': names})]),
                _result('f0', 'Saved at family_names: ' + json.dumps(names)),
                _answer(practice))
    assert chat.messages[-1].get('content') == practice


def test_a_narration_quoting_one_saved_name_is_never_the_reply(story_turn):
    """Review rv_R231_223 F1: words that narrate the save and quote one value
    it saved, longer than the answer after the save's result.  A saved name
    inside a sentence is not the words' content (request 1795337344's shape);
    the answer stays."""
    up = 'saved_answer_quoted_name'
    seed, agents = story_turn(up, step='Ask the parent for the home Tamil names.',
                              words='Amma and Appa')
    words = ("Perfect! The parent has shared the information: Mother **Amma**, "
             "Father **Appa**. I'll note that for now.")
    answer = 'Say Amma!'
    assert len(words) > len(answer)
    chat = _run(up, seed, agents,
                _words_on('q', words, [('save_data_in_memory',
                                        {'key': 'family_names',
                                         'value': {'mother': 'Amma'}})]),
                _result('q0', 'Saved at family_names'),
                _answer(answer))
    assert chat.messages[-1].get('content') == answer


def test_a_note_on_a_save_of_nothing_it_wrote_is_never_the_reply(story_turn):
    """F1 (build 69): a note riding a save, longer than the answer after the
    save's result, whose words hold nothing it saved.  The answer stays."""
    up = 'saved_answer_f1_note'
    seed, agents = story_turn(up)
    note = ("I need to save Arjun's attempt text to memory first. Since this is "
            "a first visit and there's no prior attempt data, I'll save the text "
            "as the last_attempt value before writing anything to the learner.")
    answer = 'Page 2: rain forms when vapour cools.'
    assert len(note) > len(answer)
    chat = _run(up, seed, agents,
                _words_on('n', note, [('save_data_in_memory',
                                       {'key': 'last_attempt',
                                        'value': {'text': 'amma amma'}})]),
                _result('n0', 'Saved at last_attempt'),
                _answer(answer))
    assert chat.messages[-1].get('content') == answer


def test_words_beside_a_call_that_is_not_a_save_are_never_the_reply(story_turn):
    """The words ride a save AND another tool: they are the model's note to
    that tool, as F1 reads them.  The answer after the results stays."""
    up = 'saved_answer_other_tool'
    seed, agents = story_turn(up)
    chat = _run(up, seed, agents,
                _words_on('m', STORY, [('save_data_in_memory',
                                        {'key': 'bedtime_stories',
                                         'value': SAVED}),
                                       ('send_presynthesized_video_to_user',
                                        {'conv_id': 'c1'})]),
                _result('m0', 'Saved at bedtime_stories: ' + json.dumps(SAVED)),
                _result('m1', 'video queued'),
                _answer(NOTE))
    assert chat.messages[-1].get('content') == NOTE
