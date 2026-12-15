"""A local model that is still loading, at its HTTP port (#291E test harness).

llama-server answers HTTP 503 while its weights load.  The body on the wire
(server.log, 14 Dec 2026 08:47:40.200 and 08:47:49.180) is LOADING below;
llm_outbound.jsonl stores only its inner object, so a test built from the
jsonl row would differ from live (design rev 4, N4).

``Engine`` is a real HTTP server on 127.0.0.1.  Each POST to its chat path
gets the next scripted ``(status, body)``, the last one repeating, and every
hit is kept.  Everything above the socket is the real code: the hook on the
real httpx (core.llm_outbound_logger), the real openai SDK and autogen,
core.http_pool.pooled_post on the real requests, the real scheduler.

Time.  The wait (#291E W1b) is ``wait_while_loading(send_once, read_text,
deadline, sleep=time.sleep)`` in core.llm_outbound_logger.  Its callers reach
it through that module at call time: the hook as a module global, pooled_post
by an import inside the function (design W1e).  ``loading`` replaces the
module attribute with a spy that hands the real function a recorded
``sleep`` and wraps ``read_text`` to see which replies it read; the clock
the deadline is read on (``time.monotonic``) moves forward by exactly what
was slept.  A caller that bound the name at import time would sleep for real
and meet the test's timeout: that contract is what the spy pins.  At HEAD the
name does not exist, so nothing waits and nothing is recorded.

``MAX_HITS`` bounds a run whose deadline never passes (a clock read some
other way): the engine then answers 500 with words that say so.
"""
import contextlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

# httpx's own send beneath any hook already installed (the one unwrap).
from tests.unit.test_claude_day_cap_holds_mid_turn import _pristine

CHAT_PATH = '/v1/chat/completions'
DEAD = 'http://127.0.0.1:1/v1'

#: The engine's answer while its weights load, exactly as it is on the wire.
LOADING = (503, {'error': {'message': 'Loading model',
                           'type': 'unavailable_error', 'code': 503}})
#: A 503 whose words do not say the model is loading.
OTHER_503 = (503, {'error': {'message': 'Service Unavailable',
                             'type': 'unavailable_error', 'code': 503}})
MAX_HITS = 400


def answer(text, finish='stop'):
    """A completion with no usage block, so nothing is metered."""
    return (200, {'id': 'cmpl-own', 'object': 'chat.completion', 'created': 1,
                  'model': 'local',
                  'choices': [{'index': 0, 'finish_reason': finish,
                               'message': {'role': 'assistant',
                                           'content': text}}]})


def error_body(message, status=503, kind='unavailable_error'):
    return (status, {'error': {'message': message, 'type': kind,
                               'code': status}})


class _Handler(BaseHTTPRequestHandler):

    def do_POST(self):                                    # noqa: N802
        raw = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        status, body = self.server.engine.reply(self.path, raw)
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):                                     # noqa: N802
        self.send_response(404)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *a):
        pass


class Engine:
    """One local model server.  ``hits`` holds each chat request body in
    order; ``on_hit(n)`` runs inside the n-th hit, before it is answered."""

    def __init__(self, path=CHAT_PATH):
        self.path = path
        self.script = [LOADING]
        self.hits = []
        self.other_paths = []
        self.on_hit = None
        self._lock = threading.Lock()
        self._srv = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        self._srv.engine = self
        self.port = self._srv.server_address[1]
        self.base = 'http://127.0.0.1:%d' % self.port
        self.url = self.base + path
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def answers(self, *replies):
        self.script = list(replies)

    def reply(self, path, raw):
        if path != self.path:
            with self._lock:
                self.other_paths.append(path)
            return 404, {'error': {'message': 'no such path here'}}
        with self._lock:
            self.hits.append(json.loads(raw.decode('utf-8')) if raw else None)
            n = len(self.hits)
        if self.on_hit:
            self.on_hit(n)
        if n > MAX_HITS:
            return 500, {'error': {'message': 'test engine: %d sends, the deadline '
                                              'never passed' % n}}
        return self.script[min(n, len(self.script)) - 1]

    def close(self):
        self._srv.shutdown()
        self._srv.server_close()


def _held_scheduler():
    """The real LlamaScheduler (one slot), counting the slots held now and
    the slots entered in all.  Built in ``loading`` so the import is lazy."""
    from core.llama_scheduler import LlamaScheduler

    class _Held(LlamaScheduler):
        def __init__(self):
            super().__init__(n_slots=1)
            self.held = 0
            self.entered = 0

        @contextlib.contextmanager
        def slot(self, rid, kind='daemon', cancel_fn=None, timeout=None):
            with super().slot(rid, kind, cancel_fn=cancel_fn,
                              timeout=timeout) as tok:
                self.entered += 1
                self.held += 1
                try:
                    yield tok
                finally:
                    self.held -= 1

    return _Held()


class Clock:
    """``time.monotonic`` moved forward only by what the wait sleeps."""

    def __init__(self, scheduler):
        self.scheduler = scheduler
        self.offset = 0.0
        self.sleeps = []           # seconds each sleep asked for
        self.held_at_sleep = []    # slots the scheduler held at each sleep
        self.read = []             # status of each reply read_text was handed
        self.waits = 0             # calls of wait_while_loading
        self.on_sleep = None
        self._real = time.monotonic

    def monotonic(self):
        return self._real() + self.offset

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.held_at_sleep.append(self.scheduler.held)
        self.offset += max(0.0, float(seconds))
        if self.on_sleep:
            self.on_sleep(len(self.sleeps))

    @property
    def slept(self):
        return sum(self.sleeps)


def _spy_on_the_wait(hook, clock, monkeypatch):
    real = getattr(hook, 'wait_while_loading', None)
    if real is None:
        return

    def wait_while_loading(send_once, read_text, deadline, *rest, **kw):
        clock.waits += 1

        def read_spy(resp):
            clock.read.append(getattr(resp, 'status_code', None))
            return read_text(resp)

        if rest:
            rest = (clock.sleep,) + tuple(rest[1:])
        else:
            kw['sleep'] = clock.sleep
        return real(send_once, read_spy, deadline, *rest, **kw)

    monkeypatch.setattr(hook, 'wait_while_loading', wait_while_loading)


@pytest.fixture
def loading(monkeypatch, tmp_path):
    """The node's own model at ``engine`` on a target port that is also the
    main port; the dead port everywhere else; logs in tmp_path."""
    import core.http_pool as http_pool
    import core.llama_scheduler as llama_scheduler
    import core.llm_outbound_logger as hook
    import core.platform_paths as platform_paths
    import core.port_registry as port_registry
    monkeypatch.setenv('HEVOLVE_LLAMA_CTX_SIZE', '32768')
    monkeypatch.setenv('HEVOLVE_LLAMA_SLOTS', '1')
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    for var in ('HEVOLVE_LLM_ENDPOINT_URL', 'HEVOLVE_LLM_API_KEY',
                'HEVOLVE_LLM_MODEL_NAME', 'HEVOLVE_ACTIVE_CLOUD_PROVIDER',
                'HEVOLVE_LLM_OUTBOUND_DISABLE', 'HEVOLVE_EXPERT_LLM_ENDPOINT_URL',
                'HEVOLVE_EXPERT_LLM_MODEL_NAME', 'HEVOLVE_EXPERT_LLM_API_KEY'):
        monkeypatch.delenv(var, raising=False)
    logs, data = tmp_path / 'logs', tmp_path / 'data'
    logs.mkdir()
    data.mkdir()
    monkeypatch.setenv('NUNBA_LOG_DIR', str(logs))
    monkeypatch.setenv('NUNBA_DATA_DIR', str(data))
    monkeypatch.setattr(platform_paths, '_cached_data_dir', str(data), raising=False)
    monkeypatch.setattr(platform_paths, 'get_log_dir', lambda *a, **k: str(logs))
    monkeypatch.setattr(port_registry, 'get_local_llm_url', lambda *a, **k: DEAD)
    monkeypatch.setattr(port_registry, 'get_local_draft_url', lambda *a, **k: DEAD,
                        raising=False)

    engine = Engine()
    scheduler = _held_scheduler()
    monkeypatch.setattr(llama_scheduler, '_scheduler', scheduler)
    clock = Clock(scheduler)
    monkeypatch.setattr(time, 'monotonic', clock.monotonic)
    _spy_on_the_wait(hook, clock, monkeypatch)
    monkeypatch.setattr(hook, '_target_ports_cache',
                        ({engine.port, hook._TARGET_PORT}, time.time() + 3600))
    monkeypatch.setattr(hook, '_configured_endpoints_cache',
                        (time.time() + 3600, frozenset()))
    monkeypatch.setattr(http_pool, '_main_llama_port_cache', str(engine.port))
    hook._close_handle()
    others = []

    def another_engine(path=CHAT_PATH):
        e = Engine(path)
        others.append(e)
        return e

    try:
        yield SimpleNamespace(engine=engine, clock=clock, scheduler=scheduler,
                              hook=hook, http_pool=http_pool,
                              another_engine=another_engine, wire=None)
    finally:
        hook._close_handle()
        engine.close()
        for e in others:
            e.close()


@pytest.fixture
def hooked(loading, monkeypatch):
    """``loading`` with the real hook on the real httpx, once.  ``wire``
    keeps each transport send: the client it went out on, whether that
    client was closed then, and the response."""
    import httpx
    pristine = _pristine(httpx.Client.send)
    wire = []

    def _transport_send(client, request, **kw):
        closed = client.is_closed
        resp = pristine(client, request, **kw)
        wire.append(SimpleNamespace(client=client, closed=closed, response=resp))
        return resp

    monkeypatch.setattr(httpx.Client, 'send', _transport_send)
    loading.hook._install_sync_patch(httpx)
    loading.wire = wire
    return loading


@contextlib.contextmanager
def turn(request_id):
    """A turn's request id, bound both ways a turn binds it: the thread-local
    chat() sets and the contextvar with_llm_context sets."""
    from core.llm_outbound_logger import request_id_context
    from hartos.threadlocal import thread_local_data
    before = thread_local_data.get_request_id()
    thread_local_data.set_request_id(request_id=request_id)
    try:
        with request_id_context(request_id):
            yield
    finally:
        thread_local_data.set_request_id(request_id=before)


def hi():
    return [{'role': 'user', 'content': 'hi'}]


def chat_body(text='hi'):
    return {'model': 'local', 'messages': [{'role': 'user', 'content': text}]}


def wrapped_assistant(base, monkeypatch):
    """The real autogen Assistant on the engine at ``base``, wrapped the way
    Nunba wraps it (as test_a_reply_with_no_completion_is_a_failed_call.py
    does), the SDK's own retries off, the self-heal report recorded instead
    of filed.  Returns (generate_reply, reports)."""
    import autogen
    from hartos import exception_collector
    from integrations.agent_lightning.wrapper import AgentLightningWrapper
    reports = []
    monkeypatch.setattr(exception_collector, 'report_subsystem_failure',
                        lambda **kw: reports.append(kw))
    assistant = autogen.AssistantAgent('Assistant', llm_config={
        'config_list': [{'model': 'local', 'api_key': 'dummy',
                         'base_url': base + '/v1', 'max_retries': 0}],
        'cache_seed': None})
    w = AgentLightningWrapper.__new__(AgentLightningWrapper)
    w.agent, w.agent_id = assistant, 'Assistant'
    w.track_rewards = w.auto_trace = False
    w.tracer = w.reward_calculator = w.current_span_id = None
    w.execution_count = 0
    return w._wrap_generate_reply(assistant.generate_reply), reports


def new_name(module, name):
    """A name #291E W1 adds, or a failure that says it is missing."""
    value = getattr(module, name, None)
    if value is None:
        pytest.fail('%s.%s does not exist (#291E W1 adds it)'
                    % (module.__name__, name))
    return value
