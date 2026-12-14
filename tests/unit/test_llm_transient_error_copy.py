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


def _error_reply(msg: str) -> str:
    """Mirror of the branch in hart_intelligence_entry, kept tiny on purpose.

    The real branch sits deep inside a request handler that needs a Flask app,
    a live llama-server and a G12 distillation future.  What this pins is the
    MAPPING (upstream text -> user copy); the surrounding plumbing is covered
    elsewhere.  A drift test below asserts the real site still uses these
    constants, so this mirror cannot silently diverge.
    """
    low = (msg or '').strip().lower()
    if any(m in low for m in C.LLM_TRANSIENT_LOADING_MARKERS):
        return C.LLM_LOADING_REPLY
    return C.LLM_GENERIC_ERROR_REPLY


def test_loading_model_maps_to_the_warming_up_copy():
    assert _error_reply('Loading model') == C.LLM_LOADING_REPLY


def test_loading_variants_are_recognised():
    for msg in ('Loading model', 'loading model', '  LOADING MODEL  ',
                'the model is loading', 'model loading, please wait'):
        assert _error_reply(msg) == C.LLM_LOADING_REPLY, msg


def test_a_real_error_does_not_get_the_warming_up_copy():
    """n_ctx overflow is a genuine failure; telling the user to wait would be
    wrong -- waiting never fixes it."""
    assert _error_reply(
        'the request exceeds the available context size') == C.LLM_GENERIC_ERROR_REPLY


def test_upstream_text_never_appears_in_the_reply():
    """The whole point: no upstream message reaches the user."""
    for msg in ('Loading model', 'n_ctx exceeded', 'CUDA out of memory',
                'slot unavailable'):
        assert msg.lower() not in _error_reply(msg).lower(), msg


def test_no_em_dash_in_user_facing_copy():
    """The original used an em dash to splice in the internal text."""
    for s in (C.LLM_LOADING_REPLY, C.LLM_GENERIC_ERROR_REPLY):
        assert '—' not in s, f'em dash in user-facing copy: {s!r}'


def test_copy_is_not_empty_and_states_an_outcome():
    for s in (C.LLM_LOADING_REPLY, C.LLM_GENERIC_ERROR_REPLY):
        assert s.strip()
        assert len(s.split()) >= 4, f'too terse to be useful: {s!r}'


def test_no_failure_sentence_asks_the_person_to_send_or_try_again():
    """Neither the loading sentence nor the internal-snag sentence asks the
    person to send, repeat or try again (owner 12-02: the server replays the
    words itself), and neither repeats the engine's own loading words."""
    from core.agent_tools import _SNAG_REPLY
    asking = re.compile(r'\b(send|resend|again|repeat|retry)\b|try again')
    for s in (C.LLM_LOADING_REPLY, _SNAG_REPLY):
        low = s.lower()
        assert not asking.search(low), f'asks the person to act again: {s!r}'
        for m in C.LLM_TRANSIENT_LOADING_MARKERS:
            assert m not in low, f'carries the engine marker {m!r}: {s!r}'


def test_real_site_uses_the_constants():
    """Drift guard: the mirror above is only valid while the real branch
    maps with the same rule.  The real branch asks the one predicate,
    core.llm_outbound_logger.is_loading_answer: a 503 whose words
    says_loading (#291E W4, rv_07ae F1; T18 in
    test_a_model_still_loading_is_said_once_and_never_asks_again.py drives
    the real branch on 503 and 500 and checks it asks it).  The mirror reads
    the words alone, so it stands for llama-server's 503 and must agree with
    says_loading on every message."""
    import os
    from core.llm_outbound_logger import says_loading
    for msg in ('Loading model', 'loading model', '  LOADING MODEL  ',
                'the model is loading', 'model loading, please wait',
                'Loading model: the local model was still loading after 90 s',
                'the request exceeds the available context size',
                'CUDA out of memory', 'slot unavailable', ''):
        want = C.LLM_LOADING_REPLY if says_loading(msg) else C.LLM_GENERIC_ERROR_REPLY
        assert _error_reply(msg) == want, msg
    p = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))),
        'hart_intelligence_entry.py')
    with open(p, encoding='utf-8') as fh:
        src = fh.read()
    assert 'LLM_LOADING_REPLY' in src
    assert 'LLM_GENERIC_ERROR_REPLY' in src
    # and the leaky f-string must not come back
    assert not re.search(r'_err_reply\s*=\s*f"I couldn', src), (
        'the raw upstream message is being spliced into the reply again')
