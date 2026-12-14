"""What the person reads when the model was still loading (#291E W3/W4).

After the wait (#291E W1, tests/unit/test_a_turn_waits_while_the_model_loads.py)
a turn whose model never finished loading ends with one sentence that says
what happened and asks the person for nothing: the server keeps their words
and replays them itself (owner ruling 2026-12-02).  One predicate,
core.llm_outbound_logger.is_loading_answer (a 503 whose words says_loading),
decides "the model is loading" for every reader: the hook's wait,
core.agent_tools.user_facing_error and the requests-path mapping in
hart_intelligence_entry.

The words themselves are the owner's to pick (design W3); these tests read
them from the constants and never spell them out, except the wrapper's
sentence, whose exact text the design gives.

Each test that fails at HEAD says why in its own assertion.
"""
import contextlib
import sys

import pytest

from tests.unit.loading_engine import (  # noqa: F401  (fixtures)
    LOADING, error_body, hi, hooked, loading, new_name, turn, wrapped_assistant)

pytestmark = pytest.mark.timeout(300)


@pytest.fixture(scope='module')
def entry():
    """hart_intelligence_entry, imported once, before ``loading`` patches the
    clock (a module fixture is set up ahead of the function ones)."""
    import hart_intelligence_entry
    return hart_intelligence_entry


def _ask_the_entry(entry, monkeypatch, url, prompt='hi'):
    """CustomGPT._call, the LangChain casual path's model call, on ``url``:
    its first call posts through _pooled_post_with_refusal_check
    (core.http_pool.pooled_post) and maps an error body to the person's
    sentence (hart_intelligence_entry.py:7020-7048 at HEAD).  The seam is
    real; only the student SSM, the stage publish and the endpoint globals
    are set for the test."""
    from hartos.threadlocal import thread_local_data
    monkeypatch.setattr(entry, 'GPT_API', url)
    monkeypatch.setattr(entry, 'DRAFT_GPT_API', url)
    monkeypatch.setattr(entry, 'LLM_AUTH_HEADERS', {})
    monkeypatch.setattr(entry, 'publish_chat_stage', lambda *a, **k: None)
    monkeypatch.setattr(entry, '_g12_kick_off_student', lambda prompt: None)
    thread_local_data.set_req_token_count(0)
    thread_local_data.set_res_token_count(0)
    return _casual_llm(entry)._call(prompt)


def _casual_llm(entry):
    """A CustomGPT with casual_conv set.  Where langchain_classic is missing
    (this test venv has langchain 0.0.230 only), hart_intelligence_entry.py
    makes ``LLM`` plain ``object`` (:330-340), so CustomGPT takes no keyword
    arguments; its other fields are then class attributes and only
    casual_conv, which has no default, is set by hand.  _call is the same
    real method either way."""
    if getattr(entry, '_LANGCHAIN_OK', True):
        return entry.CustomGPT(casual_conv=True)
    llm = entry.CustomGPT()
    llm.casual_conv = True
    return llm


@contextlib.contextmanager
def _calls_of(func):
    """Each call of ``func`` on this thread inside the block, as the set of
    module names on its stack.  Read by code object, so a caller that
    imported the function by name is seen as well as one that reads the
    module attribute.  ``func`` None records nothing."""
    seen = []
    code = getattr(func, '__code__', None)
    if code is None:
        yield seen
        return
    before = sys.getprofile()

    def profile(frame, event, arg):
        if event == 'call' and frame.f_code is code:
            mods, f = set(), frame.f_back
            while f is not None and len(mods) < 60:
                mods.add(f.f_globals.get('__name__', ''))
                f = f.f_back
            seen.append(mods)

    sys.setprofile(profile)
    try:
        yield seen
    finally:
        sys.setprofile(before)


def test_t10_a_model_still_loading_reads_as_the_loading_sentence(hooked):
    """T10, FAILS AT HEAD: the exception a turn ends with after the bound
    (T3) reaches the person through user_facing_error as LLM_LOADING_REPLY,
    a failed turn by is_user_facing_error.  At HEAD the person reads
    "I couldn't finish that: Error code: 503 - ..."."""
    import openai
    from core import constants as C
    from core.agent_tools import is_user_facing_error, user_facing_error
    e = hooked.engine
    e.answers(LOADING)
    client = openai.OpenAI(base_url=e.base + '/v1', api_key='dummy', max_retries=0,
                           timeout=10.0)
    try:
        with turn('turn_t10'), pytest.raises(openai.APIStatusError) as caught:
            client.chat.completions.create(model='local', messages=hi())
    finally:
        client.close()
    reply = user_facing_error(caught.value)
    assert reply == C.LLM_LOADING_REPLY, 'the person would read %r' % reply
    assert is_user_facing_error(reply)


def test_t11_the_wrappers_fallback_says_what_happened_and_asks_nothing(hooked, monkeypatch):
    """T11, FAILS AT HEAD: the agent wrapper's sentence after an engine that
    could not serve the reply (500, re-sampled twice) is the design's
    sentence, without "Could you rephrase the request, or try breaking it
    into smaller steps?"."""
    e = hooked.engine
    e.answers(error_body('Failed to parse tool call arguments', status=500,
                         kind='server_error'))
    generate_reply, reports = wrapped_assistant(e.base, monkeypatch)
    with turn('turn_t11'):
        got = generate_reply(messages=hi())
    assert got == ('I had trouble getting a usable response from the model '
                   'for that step.'), 'the person would read %r' % got
    assert len(reports) == 1, reports


def test_t12_the_casual_path_says_the_loading_sentence_only_after_the_wait(
        entry, loading, monkeypatch):
    """T12, FAILS AT HEAD: the requests path (CustomGPT._call ->
    _pooled_post_with_refusal_check -> pooled_post) waits while the model
    loads, then maps the last loading answer to LLM_LOADING_REPLY.  At HEAD
    the first 503 is mapped at once, after one send.

    The seam is the real one (_ask_the_entry).  The copy file's hand mirror
    of the mapping (``_error_reply``) was the anti-pattern this test
    replaces: a mirror passes while the real site drifts (it did, rv_6ba1
    F1), and it is now gone."""
    from core import constants as C
    from core.http_pool import LLM_COMPLETION_TIMEOUT
    e, clock = loading.engine, loading.clock
    e.answers(LOADING)
    real_start = clock._real()
    with turn('turn_t12'):
        reply = _ask_the_entry(entry, monkeypatch, e.url)
    real = clock._real() - real_start
    assert len(e.hits) > 1, (
        '%d send: the first 503 was mapped to the person\'s sentence at once; '
        'nothing waited while the model loaded (reply %r)' % (len(e.hits), reply))
    assert reply == C.LLM_LOADING_REPLY, 'the person would read %r' % reply
    bound = min(float(new_name(C, 'LLM_LOAD_WAIT_S')), float(LLM_COMPLETION_TIMEOUT[1]))
    assert len(e.hits) == len(clock.sleeps) + 1, (len(e.hits), len(clock.sleeps))
    assert clock.slept <= bound + 1e-6, (clock.slept, bound)
    assert clock.slept + real >= bound - 2.0, (clock.slept, real, bound)


_TEXTS = ('Loading model', 'the model is loading', 'model loading, please wait',
          'the request exceeds the available context size', 'CUDA out of memory')


def _engine_error(url, text, status=503):
    """The exception a turn ends with when the engine at ``url`` answers
    ``status`` with ``text``: the openai SDK's own InternalServerError on the
    real httpx reply, as autogen re-raises it (measured 14 Dec 2026 on the
    real autogen + openai against a loading engine: openai.InternalServerError,
    status_code 503).  Built as the SDK builds it: the message quotes the
    whole body, ``body`` is its inner error object."""
    import httpx
    import openai
    status, body = error_body(text, status=status)
    response = httpx.Response(status, request=httpx.Request('POST', url), json=body)
    return openai.InternalServerError('Error code: %d - %r' % (status, body),
                                      response=response, body=body['error'])


def test_t18_one_predicate_decides_loading_for_every_reader(entry, loading, monkeypatch):
    """T18: for each engine answer (status and message), user_facing_error
    and the requests-path mapping agree with is_loading_answer, and each asks
    it: the agent_tools reader directly, the hart_intelligence_entry reader
    outside pooled_post's own wait.  A 500 that says "Loading model" is a
    load for neither (rv_07ae F1: at 07ae8c168 the mapping still asked the
    words alone, so for that answer a casual turn said the model was loading
    and an agent turn did not).  Whatever the answer, the casual turn's
    person reads one of the two sentences and never the engine's words
    (live 2026-08-18 it read "I couldn't process that request - Loading
    model"); this replaces the copy file's words-only mirror (rv_6ba1 F1)."""
    from core import constants as C
    from core.agent_tools import user_facing_error
    is_loading_answer = loading.hook.is_loading_answer
    e = loading.engine
    rows, leaked = [], []
    for status in (503, 500):
        for text in _TEXTS:
            with _calls_of(is_loading_answer) as by_error:
                ufe = user_facing_error(
                    _engine_error(e.url, text, status)) == C.LLM_LOADING_REPLY
            e.answers(error_body(text, status=status))
            with turn('turn_t18'), _calls_of(is_loading_answer) as by_mapping:
                reply = _ask_the_entry(entry, monkeypatch, e.url)
            mapped = reply == C.LLM_LOADING_REPLY
            if (reply not in (C.LLM_LOADING_REPLY, C.LLM_GENERIC_ERROR_REPLY)
                    or text.lower() in str(reply).lower()):
                leaked.append((status, text, reply))
            rows.append((status, text, ufe, mapped, by_error, by_mapping))
    assert not leaked, (
        '(status, engine text, what the person read) outside the two '
        'sentences: %r' % leaked)
    disagree = [(s, t, u, m) for s, t, u, m, _, _ in rows
                if not u == m == bool(is_loading_answer(s, t))]
    assert not disagree, (
        '(status, text, user_facing_error says loading, mapping says loading) '
        'against is_loading_answer: %r' % disagree)
    for status, text, _, _, by_error, by_mapping in rows:
        assert by_error, 'user_facing_error decided %r without is_loading_answer' % (
            (status, text),)
        assert any('hart_intelligence_entry' in mods and 'core.http_pool' not in mods
                   for mods in by_mapping), (
            'the requests-path mapping decided %r without is_loading_answer' % (
                (status, text),))


def test_t19_an_agent_named_for_loading_is_not_a_model_loading():
    """T19 (rv_67cd F3), FAILS AT 67cdeb774: the plan sites hand
    user_facing_error a RuntimeError carrying the agent's own name
    (hart_intelligence_entry: 'the plan for {name} was not put on an
    approval card ...').  An agent called "Model Loading Coach" is not a
    model still loading: the person reads what did not happen, under the
    could-not-finish prefix, not LLM_LOADING_REPLY.  The loading sentence
    is for a 503 that says loading (is_loading_answer), the answer the
    engine and the hook both give."""
    from core import constants as C
    from core.agent_tools import is_user_facing_error, user_facing_error
    words = ('the plan for Model Loading Coach was not put on an approval '
             'card (refused); nothing was built')
    reply = user_facing_error(RuntimeError(words))
    assert reply != C.LLM_LOADING_REPLY, (
        'an agent name holding "model loading" read as the model still loading')
    assert reply.endswith(words), 'the person would read %r' % reply
    assert is_user_facing_error(reply)
