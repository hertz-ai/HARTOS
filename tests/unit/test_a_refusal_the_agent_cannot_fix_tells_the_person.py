"""A refusal the agent cannot fix itself tells it to give the person the
failure in plain words, with what would fix it, and never to ask them to
send their message again or to try again.

THE OWNER (decisions D1/D2, 2026-12-01): "owner receives the questions
always in plain words but agents shd propose a way to fix it"; and
2026-12-02: never answer a person "say it again / send again", the server
replays a message itself.

WHAT WAS WRONG (design d2, 2026-12-04, HEAD 231616f7e)
  Only RETRY_NEVER ("tell the person what could not be done") and the
  executor's raised reply said to tell the person, and neither asked for
  the fix.  A RETRY_LATER refusal told the model "do not call it again now"
  and nothing about the person; the web search refusal said "tell the
  person plainly" in its own words, a second copy.

THE RULE (core.tool_refusal.refuse)
  * RETRY_LATER, RETRY_NEVER, RETRY_FINISH_WITHOUT and a tool that raised
    carry ONE sentence (TELL_THE_PERSON), between the fix and the retry
    sentence.  At the end it broke the finish-without readers
    (refusal_lets_step_finish, is_empty_search_result: they read the
    closing sentence; review rv_d2design C1, probe).
  * RETRY_AFTER_FIX and RETRY_OTHER_TOOL do not: the agent can fix the
    call itself.
  * Text stored before the change still reads the same.
  * The builders a tool raises (search, image, memory) return a
    core.tool_refusal.ToolRefused; the model reads its text (design d2).

    python -m pytest tests/unit/test_a_refusal_the_agent_cannot_fix_tells_the_person.py -q
"""
import os
import sys
import types

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.constants import (  # noqa: E402
    empty_search_result, is_empty_search_result, tool_reply_failed,
    tool_reply_is_step_work)
from core.tool_refusal import (  # noqa: E402
    RETRY_AFTER_FIX, RETRY_FINISH_WITHOUT, RETRY_LATER, RETRY_NEVER,
    RETRY_OTHER_TOOL, image_not_made, recall_failed, refusal_lets_step_finish,
    refuse)


def _sentence():
    from core.tool_refusal import TELL_THE_PERSON
    return TELL_THE_PERSON


def _said(reply):
    """How many times ``reply`` tells the model to tell the person."""
    return reply.lower().count('tell the person')


def _text(refusal):
    """The reply the model reads for a refusal a tool raises: the
    executor's one catch hands it str(refusal) (core.tool_logging.
    refusal_for)."""
    from core.tool_refusal import ToolRefused
    assert isinstance(refusal, ToolRefused), refusal
    return str(refusal)


# ---------------------------------------------------------------------------
# Which refusals carry it.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize('retry', [RETRY_LATER, RETRY_NEVER, RETRY_FINISH_WITHOUT])
def test_a_refusal_the_agent_cannot_fix_tells_it_to_tell_the_person(retry):
    reply = refuse('ask_person', 'three questions are already waiting',
                   'wait for an answer', retry=retry)
    assert _sentence() in reply, reply
    assert _said(reply) == 1, reply
    # Between the fix and the retry sentence, never after it.
    fix_at = reply.index('wait for an answer.')
    assert fix_at < reply.index(_sentence()), reply
    assert not reply.endswith(_sentence()), reply
    assert tool_reply_failed(reply), reply


@pytest.mark.parametrize('retry', [RETRY_AFTER_FIX, RETRY_OTHER_TOOL])
def test_a_refusal_the_agent_can_fix_itself_does_not(retry):
    reply = refuse('get_data_by_key', 'no value is stored under teach.1',
                   'call get_saved_keys first', retry=retry)
    assert _sentence() not in reply, reply
    assert _said(reply) == 0, reply


def test_the_sentence_asks_for_the_fix_and_forbids_asking_to_send_again():
    words = _sentence()
    assert words.startswith('Tell the person in plain words what could not be done')
    assert 'what would fix it' in words
    assert 'send it again' in words and 'try again' in words
    assert words.endswith('.')


def test_a_tool_that_raised_tells_it_to_tell_the_person():
    from hartos.helper import executor_refusal
    reply = executor_refusal('list_book_chapters', {'list_book_chapters': None},
                             raised=KeyError('TAOCP'))
    assert reply.startswith('Error: the list_book_chapters call could not be '
                            "done: it raised KeyError: 'TAOCP'."), reply
    assert _sentence() in reply, reply
    assert _said(reply) == 1, reply
    assert tool_reply_failed(reply), reply


def test_an_unknown_tool_is_not_told_to_tell_the_person():
    from hartos.helper import executor_refusal
    reply = executor_refusal('huggingface_search_models',
                             {'get_item': None, 'save_note': None})
    assert _sentence() not in reply, reply


# ---------------------------------------------------------------------------
# The search refusals: the sentence once, their own copy gone.
# ---------------------------------------------------------------------------
def test_the_refused_search_says_it_once():
    reply = _text(empty_search_result(['mojeek: a bot-check page']))
    assert _sentence() in reply, reply
    assert _said(reply) == 1, reply
    assert 'make up a link' in reply and 'GOOGLE_API_KEY' in reply, reply


def test_a_refused_google_key_says_it_once():
    from hartos.helper import google_search_refusal
    refused_key = types.SimpleNamespace(status_code=401)
    reply = _text(google_search_refusal(refused_key, keyless_tried=False))
    assert 'do not call google_search again now' in reply, reply
    assert _sentence() in reply, reply
    assert _said(reply) == 1, reply
    assert 'GOOGLE_API_KEY' in reply and 'SEARXNG_URL' in reply, reply


# ---------------------------------------------------------------------------
# The finish-without readers, on the new text and on text stored before it.
# ---------------------------------------------------------------------------
_OLD_SEARCH = (
    "Error: the google_search call could not be done: no search engine gave "
    "a usable answer, and no Google search key is set on this machine.  What "
    "each search engine answered: no engine reported an answer. Tell the "
    "person plainly that the web search is not available right now and why; "
    "do not make up a link or cite a source, and do not answer from memory "
    "as if it had been searched.  It may work again later, and the machine's "
    "owner can set GOOGLE_API_KEY and GOOGLE_CSE_ID, or set SEARXNG_URL to a "
    "SearXNG server. Do not call google_search again now; this step may "
    "finish without its result.")
_OLD_IMAGE = (
    "Error: the txt2img call could not be done: the image service did not "
    "deliver an image for this prompt (unreachable). Carry on without the "
    "image: put the image prompt and what the picture should show into the "
    "step's result as text, and finish the step. Do not call txt2img again "
    "now; this step may finish without its result.")


def test_an_image_refusal_still_lets_its_step_finish():
    for reply in (_text(image_not_made('txt2img', 'unreachable')), _OLD_IMAGE):
        assert refusal_lets_step_finish(reply, 'txt2img'), reply
        assert tool_reply_is_step_work(reply, 'txt2img'), reply
        assert tool_reply_failed(reply), reply


def test_a_memory_refusal_still_lets_its_step_finish():
    reply = _text(recall_failed('recall_memory', 'long-term', OSError('disk')))
    assert _sentence() in reply, reply
    assert refusal_lets_step_finish(reply, 'recall_memory'), reply
    assert tool_reply_is_step_work(reply, 'recall_memory'), reply


@pytest.mark.parametrize('said', [[], ['mojeek: a bot-check page']])
def test_an_empty_search_still_reads_as_empty_and_finishes(said, monkeypatch):
    monkeypatch.delenv('SEARXNG_URL', raising=False)
    reply = _text(empty_search_result(said))
    assert is_empty_search_result(reply), reply
    assert refusal_lets_step_finish(reply, 'google_search'), reply
    assert tool_reply_is_step_work(reply, 'google_search'), reply


def test_a_search_refusal_stored_before_still_reads_as_empty_and_finishes():
    assert is_empty_search_result(_OLD_SEARCH)
    assert refusal_lets_step_finish(_OLD_SEARCH, 'google_search')
    assert tool_reply_is_step_work(_OLD_SEARCH, 'google_search')
