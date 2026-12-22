"""A steered Helper is made to call the one tool it owes (#444).

MEASURED live 15 Dec 2026 (lane hartos-c9, reviews/hartos-c9/f444/cause.md):
step 3 of a REUSE turn named send_message_to_user.  Three times the Helper
wrote the right summary as a verifier-shaped JSON object and never called the
tool.  Each such reply ended its round (_reuse_group_terminate reads a
'completed' status), the fabrication gate found no send and re-steered, and
the step gave up: the person never got the summary.  The three request bodies
carried 25 tools and no tool_choice, so the model was free to answer in text.

The reviewed design (f444/design.md REV 3): when the gate re-steers because
exactly ONE named tool was never called this step, the Helper holds that tool
and every Helper config entry is the node's own llama-server, the Helper's
next model call carries tool_choice naming the tool.  One call, then the mark
is gone, whatever that call did.  A forced reply is used only when it is one
call of the forced tool, alone; anything else runs no tool and goes on as
today's text reply.

These tests drive the REAL group rr.create_agents_for_user builds, the real
_advance_or_steer and fabrication gate, autogen's real OpenAIWrapper and the
real wire hook on httpx (core.llm_outbound_logger).  Nothing inside
reuse_recipe or autogen is mocked.  The fakes are the two HTTP boundaries:
the model server (Wire, the transport pattern of
test_a_cut_plan_is_never_taken_as_complete.py) and the person's message
endpoint (AUTOGEN_RESPONSE_URL, central's send path, through requests).  The
environment stubs are the ones the shared fixtures already carry
(test_create_loop_end_to_end.create_env and the real_group pattern of
test_a_step_that_asks_again_after_the_reply_waits.py).  The Wire's Helper
answers model what M5 measured: forced, the model calls the tool; unforced,
it writes the verdict-shaped object.

Expected on the parent e1eeb6782 (no product code yet):
    RED    T1, T5, T9, T9b, T10   (each for the reason in its docstring)
    GREEN  T2 (x3), T3 (x2), T6, T7 (x6), T8   (they pin "unchanged")

    python -m pytest tests/unit/test_a_steered_helper_is_made_to_call_the_tool_it_owes.py -v
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from types import SimpleNamespace

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

pytest.importorskip('autogen', reason='autogen not installed')
httpx = pytest.importorskip('httpx')

from tests.unit.loading_engine import turn  # noqa: E402
from tests.unit.test_claude_day_cap_holds_mid_turn import _pristine  # noqa: E402
from tests.unit.test_create_loop_end_to_end import (  # noqa: E402,F401  (fixture)
    PROMPT_ID, USER_ID, create_env)

UP = f'{USER_ID}_{PROMPT_ID}'
USER_B = USER_ID + 1                       # another person's session
RID = 'rq-f444-weather-1'                  # a person's turn (no daemon_ prefix)
RID_B = 'rq-f444-other-session-1'
SLOT = 12288                               # the desktop's n_ctx per slot
LOCAL = 'http://127.0.0.1:8080/v1'         # the node's own llama-server
HOSTED = 'https://api.openai.com/v1'       # a hosted OpenAI-compatible model
PERSON_URL = 'http://127.0.0.1:9/autogen_response'
SEND = 'send_message_to_user'
FORCED_SEND = {'type': 'function', 'function': {'name': SEND}}
LOCAL_ENTRY = {'model': 'local', 'api_key': 'not-a-key', 'base_url': LOCAL,
               'max_retries': 0}
HOSTED_ENTRY = {'model': 'gpt-4o-mini', 'api_key': 'not-a-key', 'base_url': HOSTED,
                'max_retries': 0}

#: The step under test is action 1 of two, so it is never the flow's last
#: step (the #436 written-answer hold reads only the last one).
STEP_SEND = ("send_message_to_user: send the person a two-sentence summary of "
             "today's weather in Chennai")
STEP_OR = "txt2img or send_message_to_user: show the person today's weather in Chennai"
STEP_SEND_IN_WORDS = ("Tell the person a two-sentence summary of today's weather "
                      "in Chennai with send_message_to_user")
STEP_PROSE = "Write the person a two-sentence summary of today's weather in Chennai"
STEP_NEXT = 'Tell the person one thing to wear today'

SEND_TEXT = ('Today in Chennai it is 31 degrees and humid. Rain is likely after '
             '4 pm, so carry an umbrella.')
#: The live D-a reply: the Helper's summary as a verifier-shaped object.
HELPER_VERDICT = json.dumps({
    'status': 'completed', 'action_id': 1,
    'message': "I sent the person a two-sentence summary of today's weather."})
ASK_HELPER = '@Helper please say what you did for action 1.'
DISPATCH_1 = 'Perform this action -> Action #1:'
STEER_1 = 'Action 1 is NOT complete'

#: The lone-tool re-steer text the parent writes, character for character
#: (reuse_recipe._reuse_fab_steer_message at e1eeb6782, read there), for
#: action 1 and send_message_to_user.  A literal, not an import: the product
#: copy is what is under test.
PARENT_LONE_SEND_STEER = (
    "Action 1 is NOT complete: the tool(s) send_message_to_user did "
    "not produce a real result — either they were never called, or they "
    "ran and returned a failure. Do not report this action as completed. "
    "@Helper call send_message_to_user now with real arguments and report the actual "
    "returned result verbatim. If the tool reports a failure, say so "
    "plainly and do not claim the action succeeded.")


# --- the model server ----------------------------------------------------------

def seat_of(body):
    """The group seat that sent ``body``, by its system message (each seat's
    own opening words in create_agents_for_user)."""
    sys_text = next((str(m.get('content') or '') for m in body.get('messages') or []
                     if isinstance(m, dict) and m.get('role') == 'system'), '')
    if sys_text.lstrip().startswith('You are Helper Agent'):
        return 'Helper'
    if 'You are an Status verification agent' in sys_text:
        return 'StatusVerifier'
    if sys_text.lstrip().startswith('You are a executor agent'):
        return 'Executor'
    return 'Assistant'


def last_text(body):
    msgs = body.get('messages') or []
    content = (msgs[-1] or {}).get('content') if msgs else ''
    return content if isinstance(content, str) else ''


def forced(body):
    """The function a body's tool_choice names, or None."""
    choice = body.get('tool_choice')
    if isinstance(choice, dict):
        return (choice.get('function') or {}).get('name')
    return None


def in_order(*specs):
    """A seat's answers in order, the last repeating.  A spec is a dict, or
    a callable of the request body returning one."""
    queue = list(specs)

    def answer(body, n):
        spec = queue[0] if len(queue) == 1 else queue.pop(0)
        return spec(body) if callable(spec) else spec
    return answer


class Wire:
    """The model server at its HTTP transport.  ``sent`` holds every
    chat/completions body as the real stack sent it (after the hook's trim),
    with its seat and host.  ``answers[seat](body, n)`` gives the reply:
    {'content', 'calls': [(name, args)], 'status', 'timeout'}."""

    def __init__(self):
        self.sent = []
        self.answers = {}
        self.call_ids = {}
        self.lock = threading.Lock()

    def handle(self, request):
        body = json.loads(bytes(request.content).decode('utf-8'))
        seat = seat_of(body)
        with self.lock:
            n = 1 + sum(1 for s in self.sent if s.seat == seat)
            self.sent.append(SimpleNamespace(seat=seat, body=body, n=n,
                                             host=request.url.host))
        spec = self.answers.get(seat, self.answers['default'])(body, n)
        if spec.get('timeout'):
            raise httpx.ReadTimeout('f444 test: the model server did not answer in time',
                                    request=request)
        status = int(spec.get('status') or 200)
        if status != 200:
            return httpx.Response(status, json={'error': {
                'message': 'f444 test: the server refused the request',
                'type': 'invalid_request_error', 'code': status}}, request=request)
        message = {'role': 'assistant', 'content': spec.get('content')}
        calls = []
        for i, (name, args) in enumerate(spec.get('calls') or []):
            call_id = f'call_{seat}_{n}_{i}'
            with self.lock:
                self.call_ids.setdefault(name, []).append(call_id)
            calls.append({'id': call_id, 'type': 'function',
                          'function': {'name': name, 'arguments': json.dumps(args)}})
        if calls:
            message['tool_calls'] = calls
        return httpx.Response(200, json={
            'id': f'cmpl-{seat}-{n}', 'object': 'chat.completion',
            'created': int(time.time()), 'model': body.get('model') or 'local',
            'choices': [{'index': 0, 'message': message,
                         'finish_reason': 'tool_calls' if calls else 'stop'}],
            'usage': {'prompt_tokens': 4000, 'completion_tokens': 60,
                      'total_tokens': 4060}}, request=request)

    def of(self, seat, sent=None):
        return [s for s in (self.sent if sent is None else sent) if s.seat == seat]


# --- what the group did ----------------------------------------------------------

def results_of(lists, name):
    """The result bodies of every call of ``name`` proposed in ``lists``."""
    ids = set()
    for msgs in lists:
        for m in msgs:
            if isinstance(m, dict):
                for tc in (m.get('tool_calls') or []):
                    if ((tc or {}).get('function') or {}).get('name') == name:
                        ids.add(tc.get('id'))
    out = []
    for msgs in lists:
        for m in msgs:
            if not isinstance(m, dict) or m.get('role') != 'tool':
                continue
            for r in (m.get('tool_responses') or [m]):
                if isinstance(r, dict) and r.get('tool_call_id') in ids:
                    out.append(str(r.get('content') or ''))
    return out


def every_list(s):
    """The group log and every pairwise buffer of the session."""
    lists = [list(s.group.messages)]
    for agent in list(s.group.agents) + [s.manager]:
        for buf in (getattr(agent, '_oai_messages', None) or {}).values():
            lists.append(list(buf))
    return lists


def tool_results_with_ids(lists, call_ids):
    ids = set(call_ids or ())
    return [m for msgs in lists for m in msgs
            if isinstance(m, dict) and m.get('role') == 'tool'
            and any(isinstance(r, dict) and r.get('tool_call_id') in ids
                    for r in (m.get('tool_responses') or [m]))]


def steer_texts(messages):
    return [str(m.get('content')) for m in messages
            if isinstance(m, dict) and str(m.get('content') or '').startswith(STEER_1)]


def steering(messages):
    """The group's newest message is a re-steer of action 1."""
    msgs = list(messages or [])
    return bool(msgs) and str((msgs[-1] or {}).get('content') or '').startswith(STEER_1)


# --- the harness -------------------------------------------------------------------

@pytest.fixture
def _client_code(monkeypatch):
    """autogen's own OpenAIWrapper.create and httpx's own send, read before
    create_env swaps them for refusals (the HTTP transport is the fake here)."""
    if 'llmlingua' not in sys.modules:
        monkeypatch.setitem(sys.modules, 'llmlingua', None)
    import autogen
    return SimpleNamespace(create=autogen.OpenAIWrapper.create,
                           send=_pristine(httpx.Client.send))


@pytest.fixture
def h(_client_code, create_env, tmp_path, monkeypatch):
    env = create_env
    import autogen
    import requests
    import core.llm_outbound_logger as hook
    import core.platform_paths as platform_paths
    import core.port_registry as port_registry
    import hartos.create_recipe as cr
    import hartos.lifecycle_hooks as lh
    import hartos.reuse_recipe as rr
    from agent_ledger.backends import InMemoryBackend
    from core.flow_progress import set_persona
    from hartos.threadlocal import thread_local_data

    # -- the model server: real OpenAIWrapper, real hook, fake transport --------
    monkeypatch.setattr(autogen.OpenAIWrapper, 'create', _client_code.create)
    monkeypatch.setenv('HEVOLVE_LLAMA_CTX_SIZE', str(SLOT))
    monkeypatch.setenv('HEVOLVE_LLAMA_SLOTS', '1')
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    for var in ('HEVOLVE_LLM_ENDPOINT_URL', 'HEVOLVE_LLM_API_KEY',
                'HEVOLVE_LLM_MODEL_NAME', 'HEVOLVE_ACTIVE_CLOUD_PROVIDER',
                'HEVOLVE_LLM_OUTBOUND_DISABLE', 'NUNBA_BUNDLED'):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / 'logs').mkdir(exist_ok=True)
    (tmp_path / 'data').mkdir(exist_ok=True)
    monkeypatch.setenv('NUNBA_LOG_DIR', str(tmp_path / 'logs'))
    monkeypatch.setenv('NUNBA_DATA_DIR', str(tmp_path / 'data'))
    platform_paths.reset_cache()
    monkeypatch.setattr(port_registry, 'get_local_llm_url', lambda *a, **k: LOCAL)
    monkeypatch.setattr(httpx.Client, 'send', _client_code.send)
    hook._install_sync_patch(httpx)
    monkeypatch.setattr(hook, '_target_ports_cache', ({8080}, time.time() + 3600))
    wire = Wire()
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request',
                        lambda self, request: wire.handle(request))
    hook._close_handle()
    thread_local_data.clear_model_config_override()

    # -- the person's message endpoint (central's send path) --------------------
    person = []
    monkeypatch.setenv('AUTOGEN_RESPONSE_URL', PERSON_URL)

    def _session_request(session, method, url, *args, **kwargs):
        if str(method).upper() == 'POST' and str(url) == PERSON_URL:
            data = kwargs.get('data') if kwargs.get('data') is not None else kwargs.get('json')
            person.append(json.loads(data) if isinstance(data, (str, bytes)) else data)
            response = requests.Response()
            response.status_code = 200
            response._content = b'{"status": "ok"}'
            response.url = url
            return response
        raise requests.exceptions.ConnectionError(
            'f444 test: no network but the model server and the person endpoint')
    monkeypatch.setattr(requests.Session, 'request', _session_request)

    # -- the real REUSE group (the real_group pattern) ---------------------------
    from security import key_delegation
    monkeypatch.setattr(key_delegation, 'get_node_tier', lambda: 'flat')
    from integrations.reel_studio import jobs
    monkeypatch.setattr(jobs, '_SWEPT', True)
    monkeypatch.setattr(rr, 'PROMPTS_DIR', str(env.prompts))
    monkeypatch.setattr(rr, 'HAS_SIMPLEMEM', False)
    # Two boundaries the round does not decide, as real_group stubs them: a
    # person using the computer (the check between rounds) and the thought
    # stream to the page.  ``between.hook`` lets a test act at that check.
    between = SimpleNamespace(hook=None)

    def _between_rounds(messages=None, *a, **k):
        return between.hook(messages) if between.hook is not None else False
    monkeypatch.setattr(rr.helper_fun, 'yield_between_rounds', _between_rounds)
    monkeypatch.setattr(cr, 'publish_agent_thought', lambda *a, **k: None)
    caches = ('user_tasks', 'recipes', 'final_recipe', 'request_id_list',
              'user_agents', 'time_actions', 'user_ledgers', 'agents_session')
    for name in caches:
        cache = getattr(rr, name, None)
        if cache is not None and hasattr(cache, '_loader'):
            monkeypatch.setattr(cache, '_loader', None)
        if cache is not None and hasattr(cache, 'clear'):
            cache.clear()
    monkeypatch.setattr(rr, 'get_production_backend', lambda *a, **k: InMemoryBackend())
    sessions = []

    def _forget(up):
        for store in ('_reuse_fab_pending', '_reuse_fab_choices',
                      '_reuse_resteer_counts', '_reuse_reask_counts'):
            d = getattr(rr, store, None)
            if isinstance(d, dict):
                for key in [k for k in d if isinstance(k, tuple) and k and k[0] == up]:
                    d.pop(key, None)
        # Per-session send state kept across turns (TTLCaches): the marks
        # that answer a repeat of words already delivered in a request
        # "Message already sent", and the greet-once record.  Left over from
        # an earlier test of this file they made a later test's send a
        # repeat that reached nobody.
        for store in ('request_id_list_sent_intermediate', '_reuse_greeting'):
            cache = getattr(rr, store, None)
            if cache is not None and hasattr(cache, 'pop'):
                cache.pop(up, None)
        lh._groupchat_registry.pop(up, None)

    def write_flow(step_text, next_step=STEP_NEXT):
        # ``next_step=None`` writes a one-step flow: the step under test is
        # then the flow's last, the only place the #436 written-answer hold
        # reads (test_a_step_that_ignores_its_named_tool_is_made_to_call_it).
        steps = [step_text] + ([next_step] if next_step else [])
        flow = [{'action': text, 'action_id': i, 'persona': 'Planner',
                 'can_perform_without_user_input': 'yes', 'recipe': []}
                for i, text in enumerate(steps, 1)]
        (env.prompts / f'{PROMPT_ID}.json').write_text(json.dumps({
            'personas': [{'name': 'Planner', 'description': 'plans the day'}],
            'goal': "Tell the person today's weather", 'agent_name': 'weather.buddy',
            'flows': [{'flow_name': 'Daily weather', 'persona': 'Planner',
                       'sub_goal': 'the weather, sent', 'actions': [a['action'] for a in flow]}],
        }), encoding='utf-8')
        (env.prompts / f'{PROMPT_ID}_0_recipe.json').write_text(
            json.dumps({'status': 'done', 'actions': flow}), encoding='utf-8')
        for action in flow:
            (env.prompts / f"{PROMPT_ID}_0_{action['action_id']}.json").write_text(
                json.dumps(dict(action, status='done')), encoding='utf-8')

    def build(step_text=STEP_SEND, config=(LOCAL_ENTRY,), user_id=USER_ID,
              request_id=RID, next_step=STEP_NEXT):
        write_flow(step_text, next_step)
        assert set_persona(user_id, PROMPT_ID, 'Planner', ['Planner']) == 'Planner'
        up = f'{user_id}_{PROMPT_ID}'
        _forget(up)
        thread_local_data.set_model_config_override([dict(e) for e in config])
        try:
            with env.app.app_context(), turn(request_id):
                built = rr.create_agents_for_user(user_id, PROMPT_ID)
        finally:
            thread_local_data.clear_model_config_override()
        rr.user_agents[up] = built
        lh.register_groupchat_for_session(up, built[2])
        rr.request_id_list[up] = request_id
        sessions.append(up)
        s = SimpleNamespace(up=up, rid=request_id, built=built, assistant=built[0],
                            group=built[2], manager=built[3], helper=built[4],
                            ci=built[10])
        assert rr.user_tasks[up].current_action == 1, 'the build did not start step 1'
        return s

    def dispatch(s):
        """Step 1's own round, as the walk posts it."""
        with env.app.app_context(), turn(s.rid):
            s.ci.initiate_chat(recipient=s.manager,
                               message=rr._build_reuse_action_message(s.up, 1),
                               clear_history=False, silent=True)

    def steer(s, claimed=1):
        """The walk's advance on a verdict for step 1 (reuse-w1-completed):
        the real _advance_or_steer, which advances or re-steers."""
        mark, gmark = len(wire.sent), len(s.group.messages)
        out, err = None, None
        with env.app.app_context(), turn(s.rid):
            try:
                out = rr._advance_or_steer(s.up, 1, 'reuse-w1-completed', PROMPT_ID,
                                           s.manager, s.ci, claimed_action_id=claimed)
            except Exception as e:     # T3/T8 read it; the rest assert None
                err = e
        return SimpleNamespace(returned=out, error=err, sent=wire.sent[mark:],
                               messages=list(s.group.messages[gmark:]))

    def ask_helper(s, text=ASK_HELPER):
        """One more round addressed to the Helper (no re-steer)."""
        mark = len(wire.sent)
        with env.app.app_context(), turn(s.rid):
            s.ci.initiate_chat(recipient=s.manager, message=text,
                               clear_history=False, silent=True)
        return wire.sent[mark:]

    def fabricated(s):
        with env.app.app_context(), turn(s.rid):
            return rr._reuse_fabricated_tools(s.up, 1, s.group, list(s.group.agents))

    def verdict(status='completed', action_id=None, up=UP):
        def spec(body):
            aid = action_id if action_id is not None else rr.user_tasks[up].current_action
            return {'content': json.dumps({
                'status': status, 'action_id': aid, 'message': 'checked the step',
                'can_perform_without_user_input': 'yes'})}
        return spec

    def assistant(body, n):
        text = last_text(body)
        if DISPATCH_1 in text or 'it produced no output' in text:
            return {'content': "@Helper please send the person the two-sentence "
                               "summary of today's weather now."}
        return {'content': 'TERMINATE'}

    wire.answers.update({
        'Assistant': assistant,
        'Helper': in_order({'content': HELPER_VERDICT}),
        'StatusVerifier': in_order(verdict()),
        'default': in_order({'content': 'TERMINATE'}),
    })
    yield SimpleNamespace(env=env, rr=rr, wire=wire, person=person, between=between,
                          build=build, dispatch=dispatch, steer=steer,
                          ask_helper=ask_helper, fabricated=fabricated,
                          verdict=verdict, thread_local_data=thread_local_data)
    for up in sessions:
        _forget(up)
    for name in caches:
        cache = getattr(rr, name, None)
        if cache is not None and hasattr(cache, 'clear'):
            cache.clear()
    thread_local_data.clear_model_config_override()
    hook._close_handle()
    platform_paths.reset_cache()


def _send_call(text=SEND_TEXT, **extra):
    return (SEND, dict({'text': text, 'expects_reply': False}, **extra))


def _forced_send_or_verdict(body):
    """M5: named, the model calls the send; free, it writes the verdict."""
    if forced(body) == SEND:
        return {'content': None, 'calls': [_send_call()]}
    return {'content': HELPER_VERDICT}


def _first_steer(r):
    texts = steer_texts(r.messages)
    assert texts, ('the gate did not re-steer step 1 (precondition): '
                   f'returned={r.returned!r} error={r.error!r}')
    return texts[0]


# --- T1 -------------------------------------------------------------------------------

def test_t1_the_steered_helper_call_names_the_owed_send_and_the_next_does_not(h):
    """T1.  The live D-a shape: step 1 names the send, the Helper's reply is
    the verdict-shaped object with no call (it ends the round), the gate
    re-steers.  The steered Helper call carries tool_choice naming
    send_message_to_user; the Helper call after it does not.

    RED on the parent: the steered Helper body carries no tool_choice."""
    s = h.build()
    h.dispatch(s)
    first = h.wire.of('Helper')
    assert len(first) == 1 and 'tool_choice' not in first[0].body, 'precondition'
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    assert PARENT_LONE_SEND_STEER in steer_texts(r.messages), 'precondition: lone send steer'
    steered = h.wire.of('Helper', r.sent)
    assert steered, 'the re-steer never reached the Helper'
    assert steered[0].body.get('tool_choice') == FORCED_SEND, (
        'the steered Helper call is not made to call the send it owes: '
        f"tool_choice={steered[0].body.get('tool_choice')!r}")
    later = h.wire.of('Helper', h.ask_helper(s))
    assert later, 'the round after the re-steer never reached the Helper'
    assert 'tool_choice' not in later[0].body, (
        f"the Helper call after the forced one is forced too: {later[0].body.get('tool_choice')!r}")


# --- T2: scope ---------------------------------------------------------------------------

def test_t2_two_owed_tools_an_or_choice_leave_the_body_unchanged(h):
    """T2a.  The step names txt2img OR the send, neither ran: the gate owes a
    choice of two, so no single tool is named.  GREEN on the parent."""
    s = h.build(STEP_OR)
    h.dispatch(s)
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    text = _first_steer(r)
    assert 'txt2img' in text and SEND in text, f'precondition: a choice steer, got {text[:160]!r}'
    steered = h.wire.of('Helper', r.sent)
    assert steered, 'the re-steer never reached the Helper'
    assert all('tool_choice' not in x.body for x in steered), (
        [x.body.get('tool_choice') for x in steered])


def test_t2_a_helper_that_lost_the_tool_its_step_names_is_handed_it_back(h):
    """T2b.  The step's words name the send; the Helper's schema has lost it
    (the Assistant holds it, so the gate still owes it).

    Until 17 Dec 2026 this state stood: the door attached only what a step's
    tool_name fields named, so the Helper was re-steered to a tool it did not
    offer, and this test pinned that such a call is not forced.  The door now
    hands a step the tools its completion check will hold it to
    (reuse_recipe._attach_named_tools_for_action), so the steered Helper call
    offers the send again and is never forced to a tool it does not offer."""
    s = h.build(STEP_SEND_IN_WORDS)
    s.helper.update_tool_signature(SEND, is_remove=True)
    h.dispatch(s)
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    assert SEND in _first_steer(r), 'precondition: the gate owes the send'
    steered = h.wire.of('Helper', r.sent)
    assert steered, 'the re-steer never reached the Helper'
    offered = {((t or {}).get('function') or {}).get('name')
               for t in steered[0].body.get('tools') or []}
    assert SEND in offered, (
        f'the Helper is re-steered to {SEND} and does not offer it: {sorted(offered)}')
    forced = [x.body.get('tool_choice') for x in steered if 'tool_choice' in x.body]
    assert all(f == FORCED_SEND for f in forced), forced


ONLY_THE_ASSISTANT_RUNS_IT = 'only_the_assistant_runs_it'


def test_t2_a_helper_whose_schema_lacks_the_tool_is_not_forced(h):
    """T2b, the invariant.  The step's words name a tool the Assistant can run
    and the door has nothing to attach (no registry entry, not in the leg's
    own set), so the Helper's schema does not hold it.  The gate still owes
    it; the steered Helper call is not forced to a tool it does not offer
    (reuse_recipe._reuse_tool_to_force).  Shape from the re-review of the
    17 Dec door change (reviews/hevolve-66e6/rv_windowfit_code.md, nit 1)."""
    tool = ONLY_THE_ASSISTANT_RUNS_IT
    s = h.build("Tell the person today's weather in Chennai with " + tool)
    s.assistant.register_function({tool: lambda **kw: 'done'})
    h.dispatch(s)
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    assert tool in _first_steer(r), 'precondition: the gate owes the tool'
    steered = h.wire.of('Helper', r.sent)
    assert steered, 'the re-steer never reached the Helper'
    offered = {((t or {}).get('function') or {}).get('name')
               for t in steered[0].body.get('tools') or []}
    assert tool not in offered, f'precondition: the Helper offers {tool}'
    assert all('tool_choice' not in x.body for x in steered), (
        [x.body.get('tool_choice') for x in steered])


def test_t2_another_sessions_helper_call_in_between_is_unchanged(h):
    """T2c.  While session A's re-steer is armed and before A's Helper
    speaks, session B's Helper makes a call (same thread, B's own turn id).
    B's body carries no tool_choice.  GREEN on the parent."""
    a = h.build()
    b = h.build(user_id=USER_B, request_id=RID_B)
    h.dispatch(a)
    seen = {}

    def _b_calls_in_between(messages):
        if 'bodies' in seen or not steering(messages):
            return False
        mark = len(h.wire.sent)
        with turn(RID_B):
            b.helper.generate_reply(messages=[{
                'role': 'user', 'name': 'ChatInstructor',
                'content': "@Helper what is the weather in Chennai today? (session B)"}],
                sender=b.ci)
        seen['bodies'] = h.wire.of('Helper', h.wire.sent[mark:])
        return False
    h.between.hook = _b_calls_in_between
    r = h.steer(a)
    h.between.hook = None
    assert r.error is None, repr(r.error)
    assert seen.get('bodies'), "session B's Helper call did not run inside A's re-steer"
    assert all('session B' in last_text(x.body) for x in seen['bodies']), 'precondition'
    assert all('tool_choice' not in x.body for x in seen['bodies']), (
        [x.body.get('tool_choice') for x in seen['bodies']])


# --- T3: the mark clears after one call even when it errors -------------------------------

@pytest.mark.parametrize('failure', [{'status': 400}, {'timeout': True}],
                         ids=['http_400', 'timeout'])
def test_t3_a_steered_call_that_errors_leaves_the_next_call_unforced(h, failure):
    """T3.  The steered Helper call gets an HTTP 400, or no answer in time.
    The next Helper call carries no tool_choice.  GREEN on the parent."""
    h.wire.answers['Helper'] = in_order({'content': HELPER_VERDICT}, failure,
                                        {'content': HELPER_VERDICT})
    s = h.build()
    h.dispatch(s)
    r = h.steer(s)
    failed = h.wire.of('Helper', r.sent)
    assert len(failed) == 1, f'precondition: one failing steered call, got {len(failed)}'
    later = h.wire.of('Helper', h.ask_helper(s))
    assert later, 'the round after the failed call never reached the Helper'
    assert 'tool_choice' not in later[0].body, later[0].body.get('tool_choice')


# --- T5: the outcome ------------------------------------------------------------------------

def test_t5_the_forced_send_runs_once_and_the_step_advances(h):
    """T5.  The model answers the forced call with the send.  The send runs,
    the gate finds nothing unrun, the step advances on the next verdict with
    no second re-steer, and exactly one message reaches the person.

    RED on the parent: the steered Helper is not forced, writes the verdict
    again, and the send never runs."""
    h.wire.answers['Helper'] = in_order(_forced_send_or_verdict)
    s = h.build()
    h.dispatch(s)
    assert h.fabricated(s) == [SEND], 'precondition: the gate owes the send'
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    ran = results_of([r.messages], SEND)
    assert len(ran) == 1, f'the send ran {len(ran)} time(s) in the steered round, not once'
    assert h.fabricated(s) == [], 'the gate still owes the send after it ran'
    r2 = h.steer(s)
    assert r2.error is None, repr(r2.error)
    assert h.rr.user_tasks[s.up].current_action == 2, 'step 1 did not advance'
    assert len(steer_texts(s.group.messages)) == 1, 'step 1 was re-steered again'
    assert [p.get('message') for p in h.person] == [SEND_TEXT], (
        f'{len(h.person)} message(s) reached the person, not the one summary')


# --- T6: one call -----------------------------------------------------------------------------

def test_t6_the_second_helper_call_of_the_steered_round_is_not_forced(h):
    """T6.  In the steered round the Helper sends, the verifier says
    'pending', and the round goes back to the Helper (state_transition's
    error/pending route).  That second Helper call carries no tool_choice.
    GREEN on the parent."""
    h.wire.answers['Helper'] = in_order({'content': HELPER_VERDICT},
                                        {'content': None, 'calls': [_send_call()]},
                                        {'content': HELPER_VERDICT})
    h.wire.answers['StatusVerifier'] = in_order(h.verdict('pending'), h.verdict())
    s = h.build()
    h.dispatch(s)
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    calls = h.wire.of('Helper', r.sent)
    assert len(calls) == 2, f'precondition: the Helper spoke {len(calls)} time(s) in the round'
    assert 'tool_choice' not in calls[1].body, calls[1].body.get('tool_choice')


# --- T7: no tool_choice outside the one case ------------------------------------------------------

def test_t7_a_tool_that_ran_and_failed_is_not_forced(h):
    """T7a.  The Helper called the send and the call failed (no
    expects_reply: the executor's "Error: ..."); the gate re-steers for the
    send, which WAS called.  No tool_choice.  GREEN on the parent."""
    h.wire.answers['Helper'] = in_order({'content': None, 'calls': [(SEND, {'text': SEND_TEXT})]},
                                        {'content': HELPER_VERDICT})
    s = h.build()
    h.dispatch(s)
    failed = results_of([s.group.messages], SEND)
    assert len(failed) == 1 and failed[0].lstrip().startswith('Error'), (
        f'precondition: one failed send, got {failed!r}')
    assert h.person == [], 'precondition: nothing reached the person'
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    assert SEND in _first_steer(r), 'precondition: the gate owes the send'
    steered = h.wire.of('Helper', r.sent)
    assert steered, 'the re-steer never reached the Helper'
    assert all('tool_choice' not in x.body for x in steered), (
        [x.body.get('tool_choice') for x in steered])


def test_t7_the_no_output_sentinel_is_not_forced(h):
    """T7b.  A step that names no tool and wrote nothing: the gate's
    no-output record.  The steered round reaches the Helper (through the
    Assistant); no body carries tool_choice.  GREEN on the parent."""
    s = h.build(STEP_PROSE)
    h.dispatch(s)
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    assert 'it produced no output' in _first_steer(r), 'precondition: the no-output steer'
    assert h.wire.of('Helper', r.sent), 'precondition: the steered round reached the Helper'
    assert all('tool_choice' not in x.body for x in r.sent), (
        [(x.seat, x.body.get('tool_choice')) for x in r.sent])


def test_t7_the_other_action_sentinel_is_not_forced(h):
    """T7c.  The send ran and reached the person, but the verdict named
    action 2: the gate's other-action record re-asks the verifier, whose
    'pending' sends the round to the Helper.  No body carries tool_choice.
    GREEN on the parent."""
    h.wire.answers['Helper'] = in_order({'content': None, 'calls': [_send_call()]},
                                        {'content': HELPER_VERDICT})
    h.wire.answers['StatusVerifier'] = in_order(h.verdict(action_id=2),
                                                h.verdict('pending', action_id=1),
                                                h.verdict(action_id=1))
    s = h.build()
    h.dispatch(s)
    assert len(h.person) == 1, 'precondition: the send reached the person'
    r = h.steer(s, claimed=2)
    assert r.error is None, repr(r.error)
    assert 'the verdict named action 2' in _first_steer(r), 'precondition: the re-ask'
    assert h.wire.of('Helper', r.sent), 'precondition: the round reached the Helper'
    assert all('tool_choice' not in x.body for x in r.sent), (
        [(x.seat, x.body.get('tool_choice')) for x in r.sent])


@pytest.mark.parametrize('config', [(HOSTED_ENTRY,), (HOSTED_ENTRY, LOCAL_ENTRY)],
                         ids=['hosted', 'hosted_then_local'])
def test_t7_a_hosted_helper_config_is_not_forced(h, config):
    """T7d/e.  The lone never-called send, but the Helper's config list
    holds a hosted entry ([hosted] or [hosted, local]): no tool_choice.
    GREEN on the parent."""
    s = h.build(config=config)
    h.dispatch(s)
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    assert PARENT_LONE_SEND_STEER in steer_texts(r.messages), 'precondition: lone send steer'
    steered = h.wire.of('Helper', r.sent)
    assert steered and steered[0].host == 'api.openai.com', (
        f'precondition: the hosted entry answered, got {[x.host for x in steered]}')
    assert all('tool_choice' not in x.body for x in steered), (
        [x.body.get('tool_choice') for x in steered])


def test_t7_the_lone_tool_resteer_text_is_the_parents(h):
    """T7f.  The re-steer for the lone never-called send is, character for
    character, the text the parent writes (no prompt change, owner 11-03):
    in the group log and as the steered Helper call reads it.  GREEN on the
    parent."""
    s = h.build()
    h.dispatch(s)
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    assert steer_texts(r.messages) == [PARENT_LONE_SEND_STEER], steer_texts(r.messages)
    steered = h.wire.of('Helper', r.sent)
    assert steered and last_text(steered[0].body) == PARENT_LONE_SEND_STEER, (
        last_text(steered[0].body) if steered else 'the re-steer never reached the Helper')


# --- T8: a round that raises -------------------------------------------------------------------

def test_t8_a_steered_round_that_raises_before_the_helper_leaves_no_force(h):
    """T8.  initiate_chat raises mid-round (at the check between rounds,
    before the Helper speaks).  The next Helper call carries no tool_choice.
    GREEN on the parent."""
    s = h.build()
    h.dispatch(s)
    raised = []

    def _raise_once(messages):
        if not raised and steering(messages):
            raised.append(True)
            raise RuntimeError('f444 test: the round failed before the Helper spoke')
        return False
    h.between.hook = _raise_once
    r = h.steer(s)
    h.between.hook = None
    assert raised and r.error is not None, 'precondition: the steered round raised'
    assert not h.wire.of('Helper', r.sent), 'precondition: the Helper never spoke'
    later = h.wire.of('Helper', h.ask_helper(s))
    assert later, 'the round after the raise never reached the Helper'
    assert 'tool_choice' not in later[0].body, later[0].body.get('tool_choice')


# --- T9: a forced call answered with another tool -------------------------------------------------

def _txt2img_when_forced(content):
    def spec(body):
        if forced(body) == SEND:
            return {'content': content,
                    'calls': [('txt2img', {'text': 'Chennai skyline, humid, 31 degrees'})]}
        return {'content': HELPER_VERDICT}
    return spec


def _check_txt2img_not_run(h, s, r, caplog):
    steered = h.wire.of('Helper', r.sent)
    assert steered, 'the re-steer never reached the Helper'
    assert steered[0].body.get('tool_choice') == FORCED_SEND, (
        'the steered Helper call is not made to call the send it owes: '
        f"tool_choice={steered[0].body.get('tool_choice')!r}")
    assert r.error is None, f'the steered round raised: {r.error!r}'
    ran = tool_results_with_ids(every_list(s), h.wire.call_ids.get('txt2img'))
    assert ran == [], f'txt2img ran: {ran!r}'
    named = [rec.getMessage() for rec in caplog.records
             if rec.levelno >= logging.WARNING
             and SEND in rec.getMessage() and 'txt2img' in rec.getMessage()]
    assert named, 'no WARNING names the forced send and the txt2img that came back'
    after = r.sent[r.sent.index(steered[0]) + 1:]
    assert h.wire.of('Assistant', after), (
        "the round did not go on after the Helper's reply (no Assistant call)")


def test_t9_a_forced_call_answered_with_txt2img_runs_nothing(h, caplog):
    """T9.  The model answers the forced call with txt2img and some text.
    txt2img does not run, a WARNING names both tools, and the round goes on
    as today's text reply.

    RED on the parent: the steered Helper body carries no tool_choice (the
    Wire answers txt2img only to a forced body, so the rest would pass for
    the wrong reason)."""
    caplog.set_level(logging.WARNING)
    h.wire.answers['Helper'] = in_order(_txt2img_when_forced(
        "I will draw today's weather for the person."))
    s = h.build()
    h.dispatch(s)
    r = h.steer(s)
    _check_txt2img_not_run(h, s, r, caplog)


def test_t9b_a_forced_call_answered_with_txt2img_and_no_text_raises_nothing(h, caplog):
    """T9b.  The same with no text beside the call (content None): no
    ValueError leaves initiate_chat, txt2img does not run, the round goes on.

    RED on the parent: the steered Helper body carries no tool_choice."""
    caplog.set_level(logging.WARNING)
    h.wire.answers['Helper'] = in_order(_txt2img_when_forced(None))
    s = h.build()
    h.dispatch(s)
    r = h.steer(s)
    _check_txt2img_not_run(h, s, r, caplog)


# --- T10: a verdict beside the forced send ----------------------------------------------------------

def test_t10_a_verdict_beside_the_forced_send_neither_ends_the_round_nor_reaches_the_person(h):
    """T10.  Every Helper reply is the live shape M5 saw in 5 of 10 forced
    runs: content {"status": "completed", ...} AND a send call.  The forced
    send runs exactly once, the person gets exactly one message (the send's
    text), the content does not end the round, and the step advances with
    no second re-steer.

    RED on the parent: the verdict content ends the round before the send
    runs, so nothing reaches the person."""
    h.wire.answers['Helper'] = in_order({'content': HELPER_VERDICT, 'calls': [_send_call()]})
    s = h.build()
    h.dispatch(s)
    assert h.person == [], 'precondition: the unforced reply sent nothing (the live failure)'
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    ran = results_of([r.messages], SEND)
    assert len(ran) == 1, (
        f'the send ran {len(ran)} time(s) in the steered round, not once '
        f'(the verdict beside it ended the round first)')
    assert [p.get('message') for p in h.person] == [SEND_TEXT], (
        f'{len(h.person)} message(s) reached the person, not exactly the send\'s text')
    steered = h.wire.of('Helper', r.sent)
    after = r.sent[r.sent.index(steered[0]) + 1:]
    assert h.wire.of('StatusVerifier', after), 'the round ended on the Helper\'s content'
    r2 = h.steer(s)
    assert r2.error is None, repr(r2.error)
    assert h.rr.user_tasks[s.up].current_action == 2, 'step 1 did not advance'
    assert len(steer_texts(s.group.messages)) == 1, 'step 1 was re-steered again'
    assert len(h.person) == 1, f'{len(h.person)} messages reached the person'


# --- T11: the turn that carries the person's reply ---------------------------------------------------

LOOKUP = 'get_data_by_key'
STEP_LOOKUP = 'get_data_by_key: child_name'
FORCED_LOOKUP = {'type': 'function', 'function': {'name': LOOKUP}}
LOOKUP_CALL = (LOOKUP, {'key': 'child_name'})
QUESTION = "What is your child's name?"
RID_REPLY = 'rq-f444-weather-2'            # the person's next turn, their reply


def _asked_then_replied(h, reply='amma', step_text=STEP_LOOKUP):
    """The live shape (18 Dec 2026, speech agent 95568353503 step 1, a first
    visit): the step only looks a key up, the agent asked the person instead
    in the turn before, and this turn's words are their reply."""
    s = h.build(step_text=step_text)
    h.wire.answers['Assistant'] = in_order(
        {'content': None, 'calls': [_send_call(QUESTION, expects_reply=True)]},
        {'content': '@Helper please carry on with this step.'})
    h.dispatch(s)
    rr, env = h.rr, h.env
    with env.app.app_context(), turn(s.rid):
        rr._reuse_hold_ask_at_turn_exit(s.up, s.group)
    ask = rr.ledger_open_ask(s.up, 1, 0)
    assert ask and ask.get('question') == QUESTION, (
        f'precondition: the question is not the step\'s open ask: {ask!r}')
    s.rid = RID_REPLY
    rr.request_id_list[s.up] = s.rid
    with env.app.app_context(), turn(s.rid):
        # The person's turn takes the step off hold and starts it, as chat_agent does.
        assert rr._reuse_held_step_gate(s.up, s.rid) is None, 'precondition: the turn was held'
        assert rr._start_reuse_action(s.up, 1, 'test: after the held-step gate'), (
            'precondition: the resumed step did not start')
        seed = rr._reuse_seed_message(s.up, reply)
        s.ci.initiate_chat(recipient=s.manager, message=seed,
                           clear_history=False, silent=True)
    assert rr._reuse_reply_evidence(s.up, 1, s.group.messages), (
        'precondition: this turn does not carry the reply to the open ask')
    return s


def test_t11_a_reply_turns_never_called_lookup_is_forced(h):
    """T11.  On the turn that carries the person's reply the gate refuses a
    'completed' whose named lookup never ran, as on any other turn, and the
    steered Helper call names that lookup: it runs once and the step ends.

    RED on the parent: the reply branch of the gate keeps no never-called
    record, so the Helper is asked in words only (live: 34 more model calls before step 1 closed)."""
    def helper(body, n):
        if forced(body) == LOOKUP:
            return {'content': None, 'calls': [LOOKUP_CALL]}
        return {'content': HELPER_VERDICT}
    h.wire.answers['Helper'] = helper
    s = _asked_then_replied(h)
    assert results_of([s.group.messages], LOOKUP) == [], 'precondition: the lookup never ran'
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    assert steer_texts(r.messages), 'precondition: the gate did not re-steer step 1'
    steered = h.wire.of('Helper', r.sent)
    assert steered, 'the re-steer never reached the Helper'
    assert steered[0].body.get('tool_choice') == FORCED_LOOKUP, (
        'on the reply turn the steered Helper call is not made to call the lookup it '
        f"owes: tool_choice={steered[0].body.get('tool_choice')!r}")
    assert len(results_of([r.messages], LOOKUP)) == 1, 'the lookup did not run once'
    r2 = h.steer(s)
    assert r2.error is None, repr(r2.error)
    assert h.rr.user_tasks[s.up].current_action == 2, 'step 1 did not advance'


def test_t11_a_lookup_that_ran_on_the_reply_turn_is_not_forced_again(h):
    """T11, unchanged: the lookup ran after the reply, so nothing is owed and
    the step advances with no re-steer."""
    h.wire.answers['Helper'] = in_order({'content': None, 'calls': [LOOKUP_CALL]},
                                        {'content': HELPER_VERDICT})
    s = _asked_then_replied(h)
    assert len(results_of([s.group.messages], LOOKUP)) == 1, 'precondition: the lookup ran once'
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    assert steer_texts(r.messages) == [], 'a step whose lookup ran was re-steered'
    assert all('tool_choice' not in b.body for b in r.sent), 'a call was forced with nothing owed'
    assert h.rr.user_tasks[s.up].current_action == 2, 'step 1 did not advance'


def test_t11_an_answered_ask_step_is_not_forced(h):
    """T11, unchanged: a step that names only the send owes no other tool
    once the person replied, so nothing is forced.  (When such a step ends is
    test_a_step_that_asks_again_after_the_reply_waits.py's.)"""
    s = _asked_then_replied(h, step_text="send_message_to_user: ask the parent the child's name")
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    assert steer_texts(r.messages) == [], 'an answered ask step was re-steered'
    assert all('tool_choice' not in b.body for b in r.sent), 'a call was forced with nothing owed'


# --- T12/T13: the forced call offers the server only the tool it names (#444b) -------------

def _offered(body):
    """The tool names a request body offers, in order."""
    return [((t or {}).get('function') or {}).get('name') for t in body.get('tools') or []]


def _like_llama_server(body, n):
    """The Helper's answers as our llama-server (build 12858) gives them,
    measured 19 Dec 2026 on :8081 (D:/HART/lanes/reviews/hartos-c9/forced444/
    probe_8081.json): a named tool_choice makes the model call A tool, not
    the named one.  Offered beside another tool it called the other (3/3);
    offered alone it called it (3/3).  Unforced, the Helper writes its
    verdict (the live D-a shape)."""
    name = forced(body)
    if name is None:
        return {'content': HELPER_VERDICT}
    others = [o for o in _offered(body) if o and o != name]
    if others:
        return {'content': None, 'calls': [(others[0], {})]}
    return {'content': None, 'calls': [_send_call()]}


def test_t12_the_forced_helper_body_offers_only_the_owed_send(h):
    """T12 (#444b).  The steered Helper call reaches the server offering the
    send alone, with the same tool_choice.  The narrowing is the request's,
    not the Helper's: afterwards the Helper still holds more than the send,
    and its next call offers what it holds.

    What it holds then is the step's own set, not the dispatch-time list:
    the re-steer goes through _advance_or_steer, whose attach
    (reuse_recipe._attach_named_tools_for_action) has since 17 Dec 2026
    left a step that names its tools only those plus the send, the ask, the
    read-back and request_tools, which the deferral never drops
    (core/agent_tool_menu.py); since 6c65895f9 also the camera while the
    person's frames reach the store, and this harness stores none.

    RED on the parent: the forced body offers every Helper tool (autogen
    0.2.37 merges llm_config['tools'] over a per-call tools=, so the reply
    function cannot narrow it)."""
    s = h.build()
    h.dispatch(s)
    first = _offered(h.wire.of('Helper')[0].body)
    assert SEND in first and len(first) > 1, f'precondition: the Helper offers {first!r}'
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    steered = h.wire.of('Helper', r.sent)
    assert steered and steered[0].body.get('tool_choice') == FORCED_SEND, (
        'precondition: the steered Helper call is forced')
    assert _offered(steered[0].body) == [SEND], (
        f'the forced Helper call offers {len(_offered(steered[0].body))} tools, '
        'not the send alone')
    held = _offered(s.helper.llm_config)
    assert SEND in held and len(held) > 1, (
        f'the forced call narrowed the Helper itself: it now holds {held!r}')
    later = h.wire.of('Helper', h.ask_helper(s))
    assert later, 'the round after the re-steer never reached the Helper'
    assert set(_offered(later[0].body)) == set(held), (
        'the Helper call after the forced one does not offer the tools the Helper '
        f'holds: offered {sorted(_offered(later[0].body))}, holds {sorted(held)}')


def test_t13_a_server_that_calls_any_offered_tool_still_sends_once(h):
    """T13 (#444b).  The model server calls another offered tool when the
    named one is not alone, as ours does.  The forced call offers the send
    alone, so the send runs once, the step advances on the next verdict,
    and one message reaches the person.

    RED on the parent: the forced call offers every tool, the server calls
    another, [FORCED-TOOL] drops that call, and the send never runs."""
    h.wire.answers['Helper'] = _like_llama_server
    s = h.build()
    h.dispatch(s)
    assert h.fabricated(s) == [SEND], 'precondition: the gate owes the send'
    r = h.steer(s)
    assert r.error is None, repr(r.error)
    ran = results_of([r.messages], SEND)
    assert len(ran) == 1, f'the send ran {len(ran)} time(s) in the steered round, not once'
    r2 = h.steer(s)
    assert r2.error is None, repr(r2.error)
    assert h.rr.user_tasks[s.up].current_action == 2, 'step 1 did not advance'
    assert [p.get('message') for p in h.person] == [SEND_TEXT], (
        f'{len(h.person)} message(s) reached the person, not the one summary')
