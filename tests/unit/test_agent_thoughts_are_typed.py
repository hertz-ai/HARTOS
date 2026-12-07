"""What the person sees as an agent's "thinking" is the agent's own working
text, never the pipeline's control text and never the reply.

Owner, 2026-12-01, on a typed tablet turn (request bf716210, agent 355,
"Hello can we practice the word apple"):

    "wtf is this why is it not sent to user via the tool ?
     [{"message2userfinal": "Hello! The word you requested is 'apple'. ...
     How is Varnila doing today?"}] why is it intermediate thought and not
     final message to user?"

Measured in that turn's log (Nunba server.log 12:27:02-12:27:53): the
StatusVerifier, not the Assistant, wrote that JSON.  The REUSE selector
correctly refused to send it ("not sending a message2userfinal from
StatusVerifier: not an answer for the user"), but publish_agent_thought had
already mirrored it raw as a "Thinking" bubble.  The ChatInstructor's steer
("Do NOT run any tool again ... Write the ANSWER for the user now") went out
the same way.

publish_agent_thought is the one thinking publisher for CREATE and REUSE
(create_recipe.py; REUSE's closure delegates to it).  These tests drive it
with the seats and texts of that turn and catch what it would publish.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest


_APPLE_REPLY = ("Hello! The word you requested is 'apple'. We also found that "
                "your child's name is Varnila. How is Varnila doing today?")
_VERDICT_WITH_REPLY = '{\n  "message2userfinal": "%s"\n}' % _APPLE_REPLY
_STEER = ("Do NOT run any tool again and do NOT emit another status object. "
          "Not every action this request needed was done: these tools did not "
          "run for action 1: get_data_by_key. Write the ANSWER for the user "
          "now, in your own words.")


@pytest.fixture
def published(monkeypatch):
    """Every thinking bubble publish_agent_thought sends, as text."""
    import core.peer_link.crossbar_publish as cp
    import hartos.create_recipe as cr
    sent = []
    monkeypatch.setattr(cp, 'publish_thinking_trace',
                        lambda text=None, **_k: sent.append(text))
    return sent, cr.publish_agent_thought


def _say(publish, seat, content):
    publish(SimpleNamespace(name=seat),
            [{'role': 'user', 'name': seat, 'content': content}], '10202')


def test_the_verifiers_answer_key_is_never_a_thought(published):
    sent, publish = published
    _say(publish, 'StatusVerifier', _VERDICT_WITH_REPLY)
    assert sent == []


def test_the_verifiers_verdict_is_never_a_thought(published):
    sent, publish = published
    _say(publish, 'StatusVerifier',
         '{"status": "pending", "action_id": 1, "message": "Pending: the '
         'assistant asked for the child\'s name."}')
    assert sent == []


def test_the_steer_is_never_a_thought(published):
    sent, publish = published
    _say(publish, 'ChatInstructor', _STEER)
    assert sent == []


def test_terminate_is_never_a_thought(published):
    sent, publish = published
    _say(publish, 'Assistant', 'TERMINATE')
    assert sent == []


def test_the_assistants_answer_key_alone_is_not_a_thought(published):
    """The reply goes out through the reply channel (REUSE's selector sends
    it, the turn's reply carries it); a thought copy shows it twice, the first
    time as raw JSON."""
    sent, publish = published
    _say(publish, 'Assistant', '{"message2userfinal": "%s"}' % _APPLE_REPLY)
    assert sent == []


def test_the_assistants_note_beside_an_answer_key_is_the_thought(published):
    sent, publish = published
    _say(publish, 'Assistant',
         'I found the name in memory.\n{"message2userfinal": "%s"}' % _APPLE_REPLY)
    assert sent == ['I found the name in memory.']


def test_the_assistants_own_working_text_is_still_a_thought(published):
    sent, publish = published
    _say(publish, 'Assistant', "Let me look up the child's name first.")
    assert sent == ["Let me look up the child's name first."]


def test_a_delivery_ack_is_still_not_a_thought(published):
    sent, publish = published
    _say(publish, 'Assistant',
         'Message sent successfully to user with request_id: bf716210')
    assert sent == []


# Live 2026-12-01 16:13 IST, agent 355, request bl1201-902829b0df: the
# parent saw a tool's result as a "Thinking" bubble.  A tool result is
# written by the working seat that holds the function, so the seat check
# lets it through; it is the tool's output, not the agent's thought.
_KEY_NOT_FOUND = ("Key not found in stored data. Nothing is saved at "
                  "home_language. This person has nothing saved in this memory "
                  "yet. If nothing was saved yet, this is a first visit: carry "
                  "on without it.")


@pytest.mark.parametrize('seat', ['Helper', 'Assistant', 'Executor'])
def test_a_tool_result_is_never_a_thought(published, seat):
    sent, publish = published
    publish(SimpleNamespace(name=seat),
            [{'role': 'tool', 'name': seat, 'content': _KEY_NOT_FOUND,
              'tool_responses': [{'tool_call_id': 'call_1', 'role': 'tool',
                                  'content': _KEY_NOT_FOUND}]}], '10202')
    assert sent == []


def test_an_old_style_function_result_is_never_a_thought(published):
    sent, publish = published
    publish(SimpleNamespace(name='Helper'),
            [{'role': 'function', 'name': 'get_data_by_key',
              'content': _KEY_NOT_FOUND}], '10202')
    assert sent == []
