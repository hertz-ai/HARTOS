"""A turn that ends on a save step replies with the lesson, not the save
step's chatter, even when the save step did not finish.

MEASURED 2026-11-30 08:51-08:52 IST, owner's tablet, agent 354 Personalised
Learning Tutor, request 09894b6e (frozen_debug + llm_outbound.jsonl):

  * step 2 ("Write this turn's reply to the learner yourself ...") wrote the
    page-2 lesson ("Stage 2: The Overview ... Imagine the atmosphere as a
    giant, invisible sponge");
  * step 3 ("Call save_data_in_memory with the key teach.<that same user
    id> ...") wrote library options first ("Great! I can see you have a book
    called "How Rain Happens" with 3 pages ...", llm_outbound row 08:52:04),
    then its save, and did not finish;
  * [SYNTHESIS] unfinished=['action 3 did not finish'] posted the INCOMPLETE
    steer, the round wrote nothing answer-shaped ("still control JSON:
    True"), and the finaliser's walk back delivered the newest answer-shaped
    message: the library options.  The learner never got the lesson.

The walk back now replies, for words written before the synthesis round,
with _reuse_turn_written_reply: when the turn ends on steps that only save,
the answer of the step before the saves (the rule the synthesis gate already
applies when every step finished).  Words the round itself writes stay the
reply.  Driven through the real get_agent_response, fakes only at the
autogen boundary (the harness of test_a_reply_is_never_a_seats_own_note.py).

    python -m pytest tests/unit/test_the_reply_is_the_steps_accepted_answer_not_later_chatter.py -q
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Agent 354's three steps as its recipe holds them (step 2 shortened: only
# its opening words matter to the readers here).
STEP_1 = ("Call get_user_id, then get_data_by_key with the key teach.<that user "
          "id> to read this learner's saved progress: the book, chapter or topic, "
          "the page range, the pages already taught, the lesson stage, the open "
          "check question and its answer, the quiz scores, and any interrupted "
          "topic. 'Key not found' means a new learner.")
STEP_2 = ("Write this turn's reply to the learner yourself, as your own chat "
          "message to them, never through a messaging tool, from their latest "
          "message and the progress action 1 already read (do not read it "
          "again), following the Teach Yourself rules.")
STEP_3 = ("Call save_data_in_memory with the key teach.<that same user id> to "
          "save this learner's updated progress after the reply: the book, "
          "chapter or topic, the page range, the pages taught, the stage, the "
          "open check question and its answer, the scores and any interrupted "
          "topic. This step needs nothing from the learner: do it right after "
          "the reply, every turn, even when the reply asked them a question.")
STEP_3_SEARCH = ("Call google_search for a short fact about rain and tell the "
                 "learner what it found.")

# The live lesson's shape: the model's preface, then the lesson.
LESSON = ("Excellent! Now I have the content from page 2. Let me craft the lesson "
          "following the Teach Yourself rules.\n\n---\n\nSawubona! So excited to "
          "continue learning with you today! Stage 2: The Overview. Imagine the "
          "atmosphere as a giant, invisible sponge that holds water vapour. When "
          "the air cools, the sponge is squeezed and the water falls as rain. "
          "Say continue when you are ready.")
STRAY = ('Great! I can see you have a book called "How Rain Happens" with 3 '
         "pages. Let me show you what's available in your library: Chapter 1, "
         "Chapter 2, Chapter 3. Which would you like?")
HONEST = ("Here is your lesson so far, but I could not save your progress this "
          "time, so tell me the page if we lose our place.")

_TOOLS = ('get_user_id', 'get_data_by_key', 'save_data_in_memory',
          'send_message_to_user', 'list_books', 'read_book_page', 'google_search')
_F_USER, _F_PROMPT, _F_REQ = 'reply-chatter-user', 5454, 'reply-chatter-req-1'


def _dispatch(n, text):
    return {'role': 'user', 'name': 'ChatInstructor',
            'content': f'Perform this action -> Action #{n}:{text}'}


def _assistant(text, **kw):
    return {'role': 'user', 'name': 'Assistant', 'content': text, **kw}


def _verdict(n, status, message):
    return {'role': 'user', 'name': 'StatusVerifier', 'content': (
        '{"status": "%s", "action": "Action #%d", "action_id": %d, '
        '"message": "%s"}' % (status, n, n, message))}


_SAVE_CALL = _assistant('', tool_calls=[{'id': 's1', 'type': 'function', 'function': {
    'name': 'save_data_in_memory', 'arguments': '{"key": "teach.1"}'}}])
_SAVED = {'role': 'tool', 'name': 'Helper', 'content': 'Saved at teach.1',
          'tool_call_id': 's1'}


def _turn_round(step_3=STEP_3):
    """What the group wrote after the seed (action 1's dispatch), as live."""
    return [_verdict(1, 'completed', 'progress read'),
            _dispatch(2, STEP_2), _assistant(LESSON),
            _verdict(2, 'completed', 'lesson written'),
            _dispatch(3, step_3), _assistant(STRAY), _SAVE_CALL, _SAVED,
            _verdict(3, 'pending', 'waiting for the save')]


@pytest.fixture
def rr(monkeypatch):
    from unittest.mock import MagicMock
    rr = pytest.importorskip('hartos.reuse_recipe')
    pytest.importorskip('autogen', reason='autogen not installed')
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    monkeypatch.setitem(sys.modules, 'hart_intelligence',
                        SimpleNamespace(publish_async=MagicMock()))
    monkeypatch.setattr(rr, '_reuse_turn_start', rr.TTLCache(
        ttl_seconds=7200, max_size=500, name='test_reuse_turn_start_chatter'))
    return rr


def _is_synthesis_steer(message):
    """Both synthesis steers (finished and INCOMPLETE) end with this shape."""
    from hartos.reuse_recipe import _REUSE_SYNTHESIS_ANSWER_SHAPE
    return _REUSE_SYNTHESIS_ANSWER_SHAPE in str(message or '')


def _turn(rr, monkeypatch, rounds, step_3=STEP_3, history=()):
    """``rounds[0]``: what the group writes after the seed (action 1's
    dispatch); ``rounds[1]``: what it writes after the first synthesis
    steer.  Any other post gets no words: the autonomy nudge, which D3
    (owner 2026-12-02, dceb93196) posts for every step that has not asked,
    now lands between the seed and the synthesis steer.  ``history``: an
    earlier turn already in the log.  Returns (reply, the synthesis steers
    posted)."""
    from unittest.mock import patch
    from flask import Flask
    user_prompt = f'{_F_USER}_{_F_PROMPT}'
    actions = [{'action_id': i, 'action': t, 'recipe': []}
               for i, t in ((1, STEP_1), (2, STEP_2), (3, step_3))]
    monkeypatch.setattr(rr, 'recipes', {user_prompt: {'actions': actions}})
    monkeypatch.setattr(rr, 'user_tasks', {user_prompt: rr.Action(actions)})
    monkeypatch.setattr(rr, 'user_ledgers', {})
    monkeypatch.setattr(rr, 'request_id_list', {user_prompt: _F_REQ})
    monkeypatch.setattr(rr, 'request_id_list_sent_intermediate', {})
    seat = SimpleNamespace(name='Helper', llm_config={},
                           _function_map={t: (lambda **_k: '') for t in _TOOLS})
    group_chat = SimpleNamespace(messages=[dict(m) for m in history], agents=[seat])
    posted = []

    def initiate_chat(recipient, message=None, **_kw):
        group_chat.messages.append(
            {'role': 'user', 'name': 'ChatInstructor', 'content': message})
        first_steer = (_is_synthesis_steer(message)
                       and not any(map(_is_synthesis_steer, posted)))
        posted.append(message)
        if len(posted) == 1:
            written = rounds[0]
        elif first_steer:
            written = rounds[1] if len(rounds) > 1 else []
        else:
            written = []
        for m in written:
            group_chat.messages.append(dict(m))

    ci = SimpleNamespace(initiate_chat=initiate_chat)
    with patch.object(rr, 'pooled_post'), \
            patch('core.http_pool.pooled_post_once',
                  return_value=SimpleNamespace(status_code=200, text='')), \
            patch.object(rr, 'scheduler') as sched, \
            Flask('reply-chatter').app_context():
        sched.get_job.return_value = None
        reply = rr.get_agent_response(
            SimpleNamespace(name='Assistant'), ci, seat, ci,
            SimpleNamespace(_oai_messages={}), group_chat, 'teach me page 2',
            'user', _F_USER, _F_PROMPT, _F_REQ)
    return reply, [p for p in posted[1:] if _is_synthesis_steer(p)]


def test_the_lesson_goes_out_not_the_save_steps_library_options(rr, monkeypatch):
    """The 09894b6e shape: the round writes only a verdict."""
    reply, steers = _turn(rr, monkeypatch, [
        _turn_round(), [_verdict(3, 'pending', 'still waiting')]])
    assert steers, 'the synthesis round must have been asked (the live path)'
    assert 'giant, invisible sponge' in str(reply), (reply, steers)
    assert 'available in your library' not in str(reply)


def test_words_the_round_writes_stay_the_reply(rr, monkeypatch):
    """No regression: an honest report written in the synthesis round, with
    a verdict after it, is still what goes out."""
    reply, steers = _turn(rr, monkeypatch, [
        _turn_round(), [_assistant(HONEST), _verdict(3, 'pending', 'still waiting')]])
    assert reply == HONEST, (reply, steers)


def test_a_last_step_that_is_not_a_save_keeps_the_newest_answer(rr, monkeypatch):
    """No regression: when the last step names a tool whose result IS the
    answer, the walk back keeps its newest answer (today's behaviour)."""
    reply, steers = _turn(rr, monkeypatch, [
        _turn_round(STEP_3_SEARCH), [_verdict(3, 'pending', 'still waiting')]],
        step_3=STEP_3_SEARCH)
    assert 'available in your library' in str(reply), (reply, steers)


def test_an_earlier_turns_same_words_do_not_hide_this_rounds_report(rr, monkeypatch):
    """Review of f73056932, F1: an earlier turn in the log wrote the same
    honest sentence; this turn's round writes it again.  "Written before the
    round" counts only this turn (from its seed), so the report still goes
    out, not the lesson."""
    earlier = [{'role': 'user', 'name': 'ChatInstructor',
                'content': 'Perform this action -> Action #1:' + STEP_1},
               _assistant(HONEST), _verdict(1, 'completed', 'done')]
    reply, steers = _turn(rr, monkeypatch, [
        _turn_round(), [_assistant(HONEST), _verdict(3, 'pending', 'still waiting')]],
        history=earlier)
    assert reply == HONEST, (reply, steers)
