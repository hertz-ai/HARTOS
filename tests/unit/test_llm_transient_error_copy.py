"""A transient LLM state must not reach the user as raw upstream text.

Live 2026-08-18, from llm_outbound.jsonl -- the conversation the model was
later given as its own history:

    User: Hi!
    Assistant: I couldn't process that request - Loading model
    User: Hi!
    Assistant: I couldn't process that request - Loading model
    User: Yeah
    Assistant: Hi there! Ready to help with whatever you need.

"Loading model" is llama-server's answer while weights load: HTTP 503 with
{"error": {"message": "Loading model", "type": "unavailable_error",
"code": 503}} (measured, server.log 14 Dec 2026), and the error branch in
hart_intelligence_entry formatted it straight into the reply.
Three problems in one string:

  1. It leaks llama.cpp's internal wording to an end user.
  2. It reads as a permanent failure ("I couldn't process that request")
     when the state is transient -- the third turn worked.
  3. It is returned as a normal assistant turn, so it was persisted into
     conversation history and replayed to the model as a prior turn.

The loading sentence states what happened and asks the person for nothing:
the server keeps their words and replays them itself (owner ruling
2026-12-02).  Nunba's sentence for a server that is down
(routes/chatbot_routes.py) describes another situation and belongs to the
Nunba lane.
"""
import re

from core import constants as C
from core.llm_outbound_logger import is_loading_answer

# The mapping itself (an engine answer -> which sentence the person reads)
# is tested on the real branch, not on a copy of it: T12 and T18 in
# test_a_model_still_loading_is_said_once_and_never_asks_again.py call
# CustomGPT._call and check it asks is_loading_answer, and T18 checks the
# person reads one of the two sentences and never the engine's words.  This
# file once kept a words-only mirror of that branch (_error_reply); it passed
# while the real branch asked the status too (rv_6ba1 F1), so it is gone and
# the tests below ask the real predicate.


def test_loading_model_is_a_load():
    assert is_loading_answer(503, 'Loading model')


def test_loading_variants_are_recognised():
    for msg in ('Loading model', 'loading model', '  LOADING MODEL  ',
                'the model is loading', 'model loading, please wait'):
        assert is_loading_answer(503, msg), msg


def test_a_real_error_is_not_a_load():
    """n_ctx overflow is a genuine failure; telling the user to wait would be
    wrong -- waiting never fixes it."""
    assert not is_loading_answer(
        503, 'the request exceeds the available context size')


def test_no_em_dash_in_user_facing_copy():
    """The original used an em dash to splice in the internal text."""
    for s in (C.LLM_LOADING_REPLY, C.LLM_GENERIC_ERROR_REPLY):
        assert '—' not in s, f'em dash in user-facing copy: {s!r}'


def test_copy_is_not_empty_and_states_an_outcome():
    for s in (C.LLM_LOADING_REPLY, C.LLM_GENERIC_ERROR_REPLY):
        assert s.strip()
        assert len(s.split()) >= 4, f'too terse to be useful: {s!r}'


def test_no_failure_sentence_asks_the_person_to_send_or_try_again():
    """No failure sentence the person reads (the loading sentence, the
    generic error sentence, the internal-snag sentence) asks them to send,
    repeat or try again (owner 12-02: the server replays the words itself),
    and none repeats the engine's own loading words (#453: the generic one
    said "Please try again.")."""
    from core.agent_tools import _SNAG_REPLY
    asking = re.compile(r'\b(send|resend|again|repeat|retry)\b|try again')
    for s in (C.LLM_LOADING_REPLY, C.LLM_GENERIC_ERROR_REPLY, _SNAG_REPLY):
        low = s.lower()
        assert not asking.search(low), f'asks the person to act again: {s!r}'
        for m in C.LLM_TRANSIENT_LOADING_MARKERS:
            assert m not in low, f'carries the engine marker {m!r}: {s!r}'
