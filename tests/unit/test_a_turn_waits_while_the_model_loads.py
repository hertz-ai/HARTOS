"""A turn waits while the node's own model loads (#291E W1, design rev 4).

llama-server answers HTTP 503 with "Loading model" while its weights load
(server.log, 14 Dec 2026 08:47:40.200 and 08:47:49.180).  Before #291E the
first such answer went straight back to the caller: the person read a
failure for a model that was seconds from ready.  W1 waits on the wire, in
one place each transport already passes through (the httpx hook in
core.llm_outbound_logger and core.http_pool.pooled_post), for at most
core.constants.LLM_LOAD_WAIT_S or the call's own read timeout, whichever is
shorter; then the turn ends with HARTOS's own answer that no completion
came, which the agent wrapper does not re-sample.

The harness (tests/unit/loading_engine.py) is a real HTTP server on
127.0.0.1 that answers the engine's wire body; everything above the socket
is the real code.  Time is a recorded sleep and a clock moved by exactly
what was slept, so a 90 s wait takes milliseconds.

Tests that pass at HEAD are guards: what W1 must leave alone.  Each test
that fails at HEAD says why in its own assertion; names W1 adds are fetched
inside the test, so a missing name fails one test, not the file.
"""
import json
import threading
import time

import pytest

from tests.unit.loading_engine import (  # noqa: F401  (fixtures)
    LOADING, MAX_HITS, OTHER_503, answer, chat_body, hi, hooked, loading,
    new_name, turn, wrapped_assistant)

pytestmark = pytest.mark.timeout(120)


def _openai(base, **kw):
    import openai
    return openai.OpenAI(base_url=base + '/v1', api_key='dummy', max_retries=0, **kw)


# --------------------------------------------------------------------------
# The httpx hook (autogen, openai, langchain)
# --------------------------------------------------------------------------

def test_t1_a_turn_gets_the_answer_once_the_model_has_loaded(hooked):
    """T1, FAILS AT HEAD: two loading answers, then the completion.  The
    caller gets the completion; three sends; two sleeps, each taken with no
    model slot held, and each send in a slot of its own."""
    import openai
    e, clock = hooked.engine, hooked.clock
    e.answers(LOADING, LOADING, answer('loaded now'))
    client = _openai(e.base)
    try:
        with turn('turn_t1'):
            try:
                reply = client.chat.completions.create(model='local', messages=hi())
            except openai.APIStatusError as exc:
                pytest.fail("the caller got the engine's own %d after %d send(s): "
                            "nothing waited while the model loaded"
                            % (exc.status_code, len(e.hits)))
    finally:
        client.close()
    assert reply.choices[0].message.content == 'loaded now'
    assert len(e.hits) == 3, e.hits
    assert len(clock.sleeps) == 2, clock.sleeps
    assert clock.held_at_sleep == [0, 0], (
        'slept while holding a model slot: %r' % clock.held_at_sleep)
    assert hooked.scheduler.entered == 3, (
        'three sends took %d slot(s); each send takes its own'
        % hooked.scheduler.entered)


def test_t2_a_503_that_does_not_say_loading_comes_back_at_once(hooked):
    """T2, GUARD (passes at HEAD): a 503 whose words do not say the model is
    loading is the engine's answer, returned after one send, no sleep."""
    import openai
    from core.llm_outbound_logger import is_no_completion_answer
    e, clock = hooked.engine, hooked.clock
    e.answers(OTHER_503, answer('never asked for'))
    client = _openai(e.base)
    try:
        with turn('turn_t2'), pytest.raises(openai.APIStatusError) as caught:
            client.chat.completions.create(model='local', messages=hi())
    finally:
        client.close()
    assert caught.value.status_code == 503
    assert not is_no_completion_answer(caught.value)
    assert len(e.hits) == 1, e.hits
    assert clock.sleeps == []


@pytest.mark.parametrize('timeout_s', [None, 10.0],
                         ids=['openai_default_timeout', 'ten_second_timeout'])
def test_t3_a_model_still_loading_at_the_bound_is_hartos_own_answer(hooked, timeout_s):
    """T3, FAILS AT HEAD: the model never finishes loading.  After the bound,
    min(LLM_LOAD_WAIT_S, the call's read timeout), the caller gets HARTOS's
    own 503: code NO_COMPLETION_CODE, x-should-retry false, words naming the
    loading.  Sends are bounded: one more than the sleeps, each sleep 0.5 s
    to 2 s, none past the deadline."""
    import openai
    from openai._constants import DEFAULT_TIMEOUT
    from core import constants as C
    from core.llm_outbound_logger import is_no_completion_answer
    e, clock = hooked.engine, hooked.clock
    e.answers(LOADING)
    client = _openai(e.base, **({} if timeout_s is None else {'timeout': timeout_s}))
    real_start = clock._real()
    try:
        with turn('turn_t3'), pytest.raises(openai.APIStatusError) as caught:
            client.chat.completions.create(model='local', messages=hi())
    finally:
        client.close()
    real = clock._real() - real_start
    exc = caught.value
    assert is_no_completion_answer(exc), (
        "the caller got the engine's own %d (code %r) after %d send(s), not "
        "HARTOS's answer that no completion came"
        % (exc.status_code, exc.code, len(e.hits)))
    assert exc.status_code == 503
    assert exc.response.headers.get('x-should-retry') == 'false'
    assert 'Loading model' in str(exc.body), exc.body
    read = DEFAULT_TIMEOUT.read if timeout_s is None else timeout_s
    bound = min(float(new_name(C, 'LLM_LOAD_WAIT_S')), read)
    sends, sleeps = len(e.hits), clock.sleeps
    assert sends == len(sleeps) + 1 < MAX_HITS, (sends, len(sleeps))
    assert all(0 < s <= 2.0 for s in sleeps), sleeps
    assert sleeps[0] <= 0.5, sleeps[:3]
    assert clock.slept <= bound + 1e-6, (clock.slept, bound)
    assert clock.slept + real >= bound - 2.0, (
        'gave up %.1f s before the %.0f s bound' % (bound - clock.slept - real, bound))


def test_t3b_the_agent_wrapper_does_not_resample_a_model_still_loading(hooked, monkeypatch):
    """T3b, FAILS AT HEAD: through the real autogen Assistant and the agent
    wrapper.  At HEAD the wrapper re-samples the engine's 503 twice and
    hands the person its fallback sentence.  After W1 the hook's own answer
    reaches the wrapper, which does not re-sample it: one wait, the turn
    fails as a failed turn, no self-heal report."""
    import openai
    from core.llm_outbound_logger import is_no_completion_answer
    e, clock = hooked.engine, hooked.clock
    e.answers(LOADING)
    generate_reply, reports = wrapped_assistant(e.base, monkeypatch)
    with turn('turn_t3b'):
        try:
            got = generate_reply(messages=hi())
        except openai.APIStatusError as exc:
            raised = exc
        else:
            pytest.fail('generate_reply returned %r after %d send(s): the wrapper '
                        're-sampled a model that was still loading' % (got, len(e.hits)))
    assert is_no_completion_answer(raised), (raised.status_code, raised.code)
    assert clock.waits == 1, 'the model call was waited on %d times' % clock.waits
    assert len(e.hits) == len(clock.sleeps) + 1, (len(e.hits), len(clock.sleeps))
    assert reports == []


def test_t4_a_hosted_endpoint_answering_loading_is_left_alone(hooked, monkeypatch):
    """T4, GUARD (passes at HEAD): a configured hosted endpoint is not the
    node's own model.  Its loading 503 comes back after one send, unchanged."""
    import openai
    from core.llm_outbound_logger import is_no_completion_answer
    gateway = hooked.another_engine('/llm/v1/chat/completions')
    gateway.answers(LOADING, answer('never asked for'))
    monkeypatch.setattr(hooked.hook, '_configured_endpoints_cache',
                        (time.time() + 3600, frozenset({('127.0.0.1', gateway.port)})))
    client = openai.OpenAI(base_url=gateway.base + '/llm/v1', api_key='dummy',
                           max_retries=0)
    try:
        with turn('turn_t4'), pytest.raises(openai.APIStatusError) as caught:
            client.chat.completions.create(model='local', messages=hi())
    finally:
        client.close()
    assert caught.value.status_code == 503
    assert not is_no_completion_answer(caught.value)
    assert len(gateway.hits) == 1, gateway.hits
    assert hooked.clock.sleeps == []
    assert hooked.engine.hits == []


def test_t5_a_cancelled_turn_stops_waiting(hooked):
    """T5, FAILS AT HEAD: the turn is cancelled while its first send is out.
    The next send's slot raises TurnCancelled, which reaches the caller; no
    send goes out after the cancel."""
    import httpx
    from core.llama_scheduler import TurnCancelled
    e, clock = hooked.engine, hooked.clock
    e.answers(LOADING, answer('too late'))
    cancelled = threading.Event()
    hooked.scheduler.bind_cancel('turn_t5', cancelled)
    e.on_hit = lambda n: cancelled.set() if n == 1 else None
    client = httpx.Client(timeout=httpx.Timeout(120.0))
    try:
        with turn('turn_t5'):
            try:
                resp = client.post(e.url, json=chat_body())
            except TurnCancelled:
                pass
            else:
                pytest.fail('the post returned %d after %d send(s): nothing waited, so '
                            'the cancel was never met' % (resp.status_code, len(e.hits)))
    finally:
        client.close()
    assert len(e.hits) == 1, 'a send went out after the turn was cancelled'
    assert len(clock.sleeps) <= 1, clock.sleeps


def test_t6_a_daemon_call_resends_on_a_fresh_background_client(hooked, monkeypatch):
    """T6, FAILS AT HEAD: a background call's client is closed between sends
    (a person's turn started).  The re-send goes out on the new background
    client, never on the closed one."""
    import httpx
    http_pool = hooked.http_pool
    e = hooked.engine
    monkeypatch.setattr(http_pool, '_bg_llm_httpx_client', None)
    e.answers(LOADING, answer('daemon answer'))
    hooked.clock.on_sleep = lambda n: http_pool.close_bg_llm_http_client()
    client = httpx.Client(timeout=httpx.Timeout(120.0))
    try:
        with turn('daemon_goal_t6'):
            resp = client.post(e.url, json=chat_body())
    finally:
        client.close()
        http_pool.close_bg_llm_http_client()
    assert resp.status_code == 200, (
        'the daemon call returned %d after %d send(s)' % (resp.status_code, len(e.hits)))
    assert resp.json()['choices'][0]['message']['content'] == 'daemon answer'
    assert len(hooked.wire) == 2, len(hooked.wire)
    first, second = hooked.wire
    assert first.client is not client, 'the daemon call did not go out on the background client'
    assert second.client is not first.client, 'the re-send went out on the closed client'
    assert not second.closed


def test_t7_a_streamed_call_gets_the_answer_unread(hooked):
    """T7, FAILS AT HEAD: stream=True.  Each loading 503 is read (to see its
    words) and closed; the 200 reaches the caller with its stream unread."""
    import httpx
    e, clock = hooked.engine, hooked.clock
    e.answers(LOADING, LOADING, answer('streamed'))
    client = httpx.Client(timeout=httpx.Timeout(120.0))
    try:
        with turn('turn_t7'):
            with client.stream('POST', e.url, json=chat_body()) as resp:
                status, consumed = resp.status_code, resp.is_stream_consumed
                body = resp.read()
    finally:
        client.close()
    assert status == 200, 'the stream opened on %d after %d send(s)' % (status, len(e.hits))
    assert not consumed, 'the 200 was read before it reached the caller'
    assert json.loads(body)['choices'][0]['message']['content'] == 'streamed'
    loading_replies = [w.response for w in hooked.wire if w.response.status_code == 503]
    assert len(loading_replies) == 2, len(loading_replies)
    assert all(r.is_stream_consumed and r.is_closed for r in loading_replies)
    assert 200 not in clock.read, clock.read


# --------------------------------------------------------------------------
# core.http_pool.pooled_post (requests)
# --------------------------------------------------------------------------

def test_t8_pooled_post_waits_while_the_model_loads(loading, monkeypatch):
    """T8, FAILS AT HEAD: the requests twin of T1.  Three sends, each counted
    and each in its own slot; each loading reply closed; the 200's text is
    never read by the wait."""
    import requests
    from core.http_pool import LLM_COMPLETION_TIMEOUT, counting_sends, pooled_post
    e = loading.engine
    e.answers(LOADING, LOADING, answer('pooled'))
    closed = []
    real_close = requests.models.Response.close

    def close(resp):
        closed.append(resp)
        return real_close(resp)

    monkeypatch.setattr(requests.models.Response, 'close', close)
    with turn('turn_t8'), counting_sends() as sends:
        resp = pooled_post(e.url, json=chat_body(), timeout=LLM_COMPLETION_TIMEOUT)
    assert resp.status_code == 200, (
        'pooled_post returned %d after %d send(s): nothing waited while the model '
        'loaded' % (resp.status_code, len(e.hits)))
    assert resp.json()['choices'][0]['message']['content'] == 'pooled'
    assert len(sends) == 3, sends
    assert len(e.hits) == 3, e.hits
    assert len({id(r) for r in closed if r.status_code == 503}) == 2, (
        [r.status_code for r in closed])
    assert 200 not in loading.clock.read, loading.clock.read
    assert loading.scheduler.entered == 3, loading.scheduler.entered


def test_t9_pooled_post_with_resend_false_sends_once(loading):
    """T9, GUARD (passes at HEAD): a caller that asked for one send gets the
    loading 503 back after one send, no sleep."""
    from core.http_pool import LLM_COMPLETION_TIMEOUT, pooled_post
    e = loading.engine
    e.answers(LOADING, answer('never asked for'))
    with turn('turn_t9'):
        resp = pooled_post(e.url, json=chat_body(), timeout=LLM_COMPLETION_TIMEOUT,
                           resend=False)
    assert resp.status_code == 503
    assert 'Loading model' in resp.text
    assert len(e.hits) == 1, e.hits
    assert loading.clock.sleeps == []


def test_t13_pooled_post_to_another_local_port_sends_once(loading):
    """T13, GUARD (passes at HEAD): a local server on a port that is not the
    node's model (not a target port) gets one send; its 503 comes back."""
    from core.http_pool import LLM_COMPLETION_TIMEOUT, pooled_post
    other = loading.another_engine()
    other.answers(LOADING, answer('never asked for'))
    with turn('turn_t13'):
        resp = pooled_post(other.url, json=chat_body(), timeout=LLM_COMPLETION_TIMEOUT)
    assert resp.status_code == 503
    assert len(other.hits) == 1, other.hits
    assert loading.clock.sleeps == []
    assert loading.engine.hits == []


def test_t14_the_draft_first_call_sends_once_and_answers_empty(loading, monkeypatch):
    """T14, GUARD (passes at HEAD): the speculative dispatcher's draft call
    (bundled mode, no separate draft server, so the main port) is a 15 s
    first guess.  It sends once and answers '' at once: a loading model is
    not waited on there (W1e: it passes resend=False)."""
    import core.autogen_config as autogen_config
    import core.port_registry as port_registry
    from integrations.agent_engine.model_registry import ModelBackend, ModelTier
    from integrations.agent_engine.speculative_dispatcher import SpeculativeDispatcher
    e = loading.engine
    e.answers(LOADING, answer('too late'))
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    monkeypatch.setattr(autogen_config, 'resolve_llm_backend',
                        lambda: ('local', {'model': 'qwen'}))
    monkeypatch.setattr(autogen_config, 'llm_http_target',
                        lambda draft=False: (e.url, {}, 'qwen-draft'))
    monkeypatch.setattr(port_registry, 'get_local_draft_url', lambda *a, **k: '')
    monkeypatch.setattr(port_registry, 'get_local_llm_url', lambda *a, **k: e.base + '/v1')
    model = ModelBackend('qwen-draft', 'Qwen draft', ModelTier.DRAFT,
                         {'model': 'qwen-draft', 'api_key': 'dummy',
                          'base_url': e.base + '/v1'})
    dispatcher = SpeculativeDispatcher.__new__(SpeculativeDispatcher)
    with turn('turn_t14'):
        got = dispatcher._dispatch_to_model(model, 'hi', 'u1', None, 'general')
    assert len(e.hits) == 1, 'the draft call went out %d time(s)' % len(e.hits)
    assert got == ''
    assert loading.clock.sleeps == []


def test_t16_pooled_post_never_asks_the_rule_for_other_urls(loading, monkeypatch):
    """T16, GUARD (passes at HEAD): a POST whose URL has no
    '/chat/completions' never asks the hook's target rule (W1e: pooled_post
    asks only for chat completions)."""
    from core.http_pool import LLM_COMPLETION_TIMEOUT, pooled_post
    hook = loading.hook
    me = threading.get_ident()
    asked = []
    real_rule, real_ports = hook._is_target_request, hook._target_ports

    def rule(*a, **k):
        if threading.get_ident() == me:
            asked.append('_is_target_request')
        return real_rule(*a, **k)

    def ports(*a, **k):
        if threading.get_ident() == me:
            asked.append('_target_ports')
        return real_ports(*a, **k)

    monkeypatch.setattr(hook, '_is_target_request', rule)
    monkeypatch.setattr(hook, '_target_ports', ports)
    with turn('turn_t16'):
        resp = pooled_post(loading.engine.base + '/v1/embeddings',
                           json={'model': 'local', 'input': 'hi'},
                           timeout=LLM_COMPLETION_TIMEOUT)
    assert resp.status_code == 404
    assert loading.engine.other_paths == ['/v1/embeddings']
    assert asked == [], asked


def test_t17_a_page_read_waits_while_the_model_loads(loading):
    """T17, FAILS AT HEAD: a book page read on the node's model (the path
    #423 measured) gets the page's words once the model has loaded, not
    None for a model seconds from ready."""
    import io
    from PIL import Image
    from integrations.vision.lightweight_backend import _read_page_with
    buf = io.BytesIO()
    Image.new('RGB', (64, 48), 'white').save(buf, 'PNG')
    e = loading.engine
    e.answers(LOADING, LOADING, answer('Page text'))
    with turn('turn_t17'):
        got = _read_page_with(e.url, buf.getvalue(), 'Read this page.', model='qwen')
    assert got == 'Page text', 'the page read gave %r after %d send(s)' % (got, len(e.hits))
    assert len(e.hits) == 3, e.hits
