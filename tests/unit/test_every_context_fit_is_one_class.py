"""Every context fit of a request is one class: ContextFit (D6, round 1).

Owner, 1 Dec: "all trimming shd be via one framework vs bespoke at multiple
places ideally via the transformer for messages and list remaining"; 2 Dec,
when the transformer cannot hold it: "the trims in a single class within a
file atleast".  Design: F:/claude_scratch/99c39a1e/b3_design/design_note.md,
REVISION 1 (reviewed in rv_b3design/verdict.md).

Pinned here, on the real code:

  1. The wire trim moved into ``core.llm_outbound_logger.ContextFit``
     unchanged.  Request shapes that need the drop (W1), a cut (W2), the
     system-prompt cut (W4), a dispatch turn's head, a report-led turn, a
     tool call's arguments (W3), and the schema compaction + max_tokens pin
     + user seed (W6, W7, W9) give exactly the outputs the old free
     function ``_trim_to_budget`` gave.  Those outputs were captured from
     the old code at 57ec30121, where the wire module was as at 421aff1a9
     (tests/fixtures/context_fit_old_outputs.json).
  2. Named change W5: the note that explains the pointers and names the
     dropped results no longer rides on the system message.  It is a user
     message standing where the trim's first change is: the first dropped
     message, or the first cut one if that is earlier, and never before the
     system message.  When that message is a tool result, the note stands
     above the call it answers: a call and its results are one unit
     (ContextFit._drop_units).  The system message is the caller's, byte
     for byte.
     A user message because the served template refuses any other place for
     a system message: Qwen3.5-4B's /apply-template on the desktop answered
     500 "System message must be at the beginning" (measured 2026-12-03).
  3. Named change X9: the visual leg's token window is the one every other
     leg reads (AUTOGEN_MESSAGE_TOKEN_BUDGET, 2500), not its own 3500.
  4. The old free functions are gone from the module: no alias, no second
     path.  The budget readers stay module functions (tests patch them).

    python -m pytest tests/unit/test_every_context_fit_is_one_class.py -q
"""
import copy
import json
import re
from pathlib import Path

import pytest

import core.llm_outbound_logger as lol
from core.constants import (
    ACTION_DISPATCH_PREFIX, ACTION_STEPS_SEPARATOR, WIRE_TRIM_SAFETY_MARGIN_TOKENS)

FIXTURE = (Path(__file__).resolve().parents[1] / 'fixtures'
           / 'context_fit_old_outputs.json')
_MAX_TOKENS = 64
_POINTER = re.compile(r'\[elided:([0-9a-f]{12}) (\d+) chars of ([a-z ]+)\]')
_NOTE_HEAD = 'Some messages below were shortened to fit.'


def _call(i, args='{}', content=None):
    return {'role': 'assistant', 'name': 'Assistant', 'content': content,
            'tool_calls': [{'id': 'c%d' % i, 'type': 'function',
                            'function': {'name': 'crawl', 'arguments': args}}]}


def _result(i, text):
    return {'role': 'tool', 'tool_call_id': 'c%d' % i, 'content': text}


def _order(n, words, steps):
    return '%s%d: Fetch the feed\n\n%s%s%s' % (
        ACTION_DISPATCH_PREFIX, n, words, ACTION_STEPS_SEPARATOR, steps)


def _body(msgs, max_tokens=_MAX_TOKENS, tools=None):
    body = {'model': 'llama', 'messages': msgs}
    if max_tokens:
        body['max_tokens'] = max_tokens
    if tools:
        body['tools'] = tools
    return body


def cases():
    """name -> (request body, per-slot window).  Built fresh on each call:
    the trim is handed its own copy, as the wire re-parses every body."""
    system = {'role': 'system', 'content': 'You are the reuse assistant. ' * 6}
    task = {'role': 'user', 'name': 'User',
            'content': 'Summarise the two pages for me.'}
    steps = '[' + ', '.join("{'step %d': 'crawl the page and keep every row'}" % k
                            for k in range(200)) + ']'
    verdict = json.dumps({
        'status': 'completed', 'action': 'Fetch feed 1', 'action_id': 1,
        'message': 'Top headlines: ' + ' | '.join(
            'story %d https://example.com/%d' % (k, k) for k in range(120))})
    tools = [{'type': 'function', 'function': {
        'name': 'crawl', 'description': 'Crawl a page.',
        'parameters': {'type': 'object', 'required': ['url'], 'properties': {
            'url': {'type': 'string', 'description': 'The page to read.'},
            'repo': {'anyOf': [{'type': 'string'}, {'type': 'null'}],
                     'default': None, 'description': 'repo'}}}}}]

    def slot(budget):
        # The window whose split leaves the messages exactly ``budget``.
        return budget + _MAX_TOKENS + WIRE_TRIM_SAFETY_MARGIN_TOKENS

    drops = [dict(system), dict(task)]
    for i in range(6):
        drops += [_call(i), _result(i, ('P%d ' % i) + 'row ' * 200)]
    drops.append({'role': 'assistant', 'name': 'Assistant', 'content': 'done'})
    return {
        # W1 drops, then W2 cuts the newest result.  The budget is under four
        # times the pointer note's cost, so plain markers go: no note.
        'w1_drops_plain': (_body(drops), slot(300)),
        # W2: one protected user turn far over the budget, cut in its middle.
        'w2_cut_plain': (_body([dict(system), {
            'role': 'user', 'name': 'User',
            'content': 'HEAD ' + 'word ' * 3000 + 'TAIL'}]), slot(250)),
        # W4: the system prompt is the mass; its middle is the last resort.
        'w4_system_plain': (_body([
            {'role': 'system', 'content': 'PERSONA ' + 'recipe step ' * 3000 + ' END'},
            {'role': 'user', 'name': 'User', 'content': 'hi'}]), slot(200)),
        # A REUSE dispatch turn keeps its marker and the person's words
        # (must_keep_head); the steps after them are what goes (keep_head_cut).
        'dispatch_turn_plain': (_body([dict(system), {
            'role': 'user', 'name': 'User',
            'content': _order(1, 'Read BBC World and send me the top story.', steps)},
            {'role': 'assistant', 'name': 'Assistant',
             'content': 'working ' * 400}]), slot(300)),
        # "<verdict>\n\n<order>": the report ahead of the order is cut from its
        # end, the order's head stays (report_lead, _report_led_cut).
        'report_led_turn_plain': (_body([dict(system), {
            'role': 'user', 'name': 'User',
            'content': verdict + '\n\n' + _order(2, 'Combine the feeds.', steps)}]),
            slot(300)),
        # W3: a call whose result is the newest message stays with it; its
        # 20,000-character arguments are cut inside one JSON object.
        'tool_args_plain': (_body([dict(system), dict(task),
                                   _call(0, json.dumps({'text': 'x ' * 10000})),
                                   _result(0, 'written')]), slot(300)),
        # W6 + W7 + W9 under budget: the schema's null branch, null default
        # and name-only description go, max_tokens is pinned, a user turn is
        # seeded into a body that has none.
        'schema_pin_seed': (_body([dict(system), {'role': 'assistant', 'content': 'a'}],
                                  max_tokens=None, tools=tools), 8192),
        # W1 with a pointer: the old call and its result are dropped and the
        # result is named; nothing is cut.
        'w1_drop_pointer': (_body([
            dict(system), _call(9, content='first try'),
            _result(9, 'OLD ' + 'old ' * 2000), dict(task), _call(1),
            _result(1, 'the new page')]), slot(900)),
        # W2 with a pointer: the page is cut and points at its original.
        'w2_cut_pointer': (_body([
            dict(system), dict(task), _call(1),
            _result(1, 'PAGEHEAD ' + ' '.join('row%d' % i for i in range(3000))
                    + ' PAGETAIL')]), slot(900)),
        # W4 with a pointer: the system prompt is cut and its pointer stays in
        # it; the note cannot stand before it.
        'w4_system_pointer': (_body([
            {'role': 'system', 'content': 'PERSONA ' + 'recipe step ' * 3000 + ' END'},
            {'role': 'user', 'name': 'User', 'content': 'hi'}]), slot(900)),
    }


#: The cases whose old output is the new output, byte for byte.
EXACT = ('w1_drops_plain', 'w2_cut_plain', 'w4_system_plain', 'dispatch_turn_plain',
         'report_led_turn_plain', 'tool_args_plain', 'schema_pin_seed')


def fitted(trim, name, monkeypatch, store):
    """``trim``'s result for case ``name``, as JSON data: the window pinned,
    the server's own count unreachable (the fixed margin), the elided store
    in ``store``, the call acting for user u1."""
    import core.cache_loaders as cl
    body, per_slot = cases()[name]
    monkeypatch.setattr(lol, '_get_budget_per_slot', lambda: per_slot)
    monkeypatch.setattr(lol, '_server_prompt_tokens', lambda body: None)
    monkeypatch.setattr(cl, 'AGENT_DATA_DIR', str(store))
    token = lol._user_id_var.set('u1')
    try:
        out = trim(body)
    finally:
        lol._user_id_var.reset(token)
    return json.loads(json.dumps(list(out)))


@pytest.fixture(scope='module')
def old():
    return json.loads(FIXTURE.read_text(encoding='utf-8'))


def _fit(name, monkeypatch, tmp_path):
    return fitted(lol.ContextFit.trim_to_budget, name, monkeypatch, tmp_path)


@pytest.mark.parametrize('name', EXACT)
def test_the_moved_trim_gives_the_old_output(name, old, monkeypatch, tmp_path):
    assert _fit(name, monkeypatch, tmp_path) == old[name]


def _note_at(messages):
    at = [i for i, m in enumerate(messages)
          if m.get('role') == 'user' and str(m.get('content')).startswith(_NOTE_HEAD)]
    assert len(at) == 1, [m.get('content', '')[:60] for m in messages]
    return at[0]


def test_a_dropped_result_is_named_where_the_drop_was(old, monkeypatch, tmp_path):
    """W5, the drop: the note stands where the dropped call was (index 1),
    the system message is the caller's, and every other message, count and
    budget is what the old trim sent."""
    name = 'w1_drop_pointer'
    body, _ = cases()[name]
    new_body, n_dropped, n_cut, before, after, budget = _fit(name, monkeypatch, tmp_path)
    old_body, o_dropped, o_cut, o_before, _o_after, o_budget = old[name]
    msgs = new_body['messages']
    at = _note_at(msgs)
    assert at == 1
    note = msgs.pop(at)
    # The old trim appended the same words to the system prompt.
    old_system = old_body['messages'][0]['content']
    assert old_system == body['messages'][0]['content'] + '\n\n' + note['content']
    assert msgs[0] == body['messages'][0]
    assert msgs == [body['messages'][0]] + old_body['messages'][1:]
    assert (n_dropped, n_cut, before, budget) == (o_dropped, o_cut, o_before, o_budget)
    assert after <= budget
    pid, n, kind = _POINTER.findall(note['content'])[0]
    assert (int(n), kind) == (len(body['messages'][2]['content']), 'a tool result')
    assert lol.read_elided(pid, lol.elision_scope(user_id='u1')) == body['messages'][2]['content']


def test_a_cut_result_is_explained_above_the_call_it_answers(monkeypatch, tmp_path):
    """W5, a cut and no drop: the cut message is a tool result, and a call
    and its result are one unit (ContextFit._drop_units), so the note stands
    right above the call, never between the call and its result (rv_d6 F1:
    6 of 119 logged eliding bodies had that split).  The system message is
    the caller's, the newest message stays last, and the body is within its
    budget."""
    body, _ = cases()['w2_cut_pointer']
    new_body, n_dropped, _n_cut, _b, after, budget = _fit(
        'w2_cut_pointer', monkeypatch, tmp_path)
    msgs = new_body['messages']
    assert n_dropped == 0 and after <= budget
    assert msgs[0] == body['messages'][0]
    at = _note_at(msgs)
    first_pointer = next(i for i, m in enumerate(msgs)
                         if i != at and _POINTER.search(str(m.get('content'))))
    assert msgs[at + 1] == body['messages'][2]  # the call, as its caller sent it
    assert at + 2 == first_pointer
    assert msgs[-1]['role'] == 'tool' and _POINTER.search(msgs[-1]['content'])
    assert 'get_data_by_key' in msgs[at]['content']


def test_the_system_prompt_cut_keeps_its_pointer_and_the_note_comes_after(
        monkeypatch, tmp_path):
    """W5 with W4 (kept, unchanged): the system prompt is cut and holds its
    own pointer; the note is the first message after it, never before it."""
    new_body, _d, _c, _b, after, budget = _fit('w4_system_pointer', monkeypatch, tmp_path)
    msgs = new_body['messages']
    assert msgs[0]['role'] == 'system'
    assert _POINTER.findall(msgs[0]['content'])[0][2] == 'the system prompt'
    assert 'get_data_by_key' not in msgs[0]['content']
    assert _note_at(msgs) == 1
    assert after <= budget


def test_the_visual_leg_keeps_the_one_message_window(monkeypatch):
    """X9: the visual leg's token limiter keeps at most the window every
    other leg keeps (AUTOGEN_MESSAGE_TOKEN_BUDGET), not 3500.  autogen keeps
    whole messages while a whole per-message cap still fits, then one cut
    message: 40 messages of about 152 tokens kept 2,754 tokens with 3500
    (measured on the old code, 2026-12-03) and 1,683 with 2500.  On a turn
    with a hosted model: on an all-local turn the wire fits the history
    instead (ContextFit.seat_window; test_one_dropper_keeps_the_prompt_start)."""
    pytest.importorskip('autogen')
    import hartos.helper as helper
    monkeypatch.setattr(helper, 'config_list', [
        {'model': 'gpt-4o', 'base_url': 'https://api.example.com/v1',
         'api_key': 'none'}])
    from autogen.agentchat.contrib.capabilities.transforms_util import count_text_tokens
    from core.constants import AUTOGEN_MESSAGE_TOKEN_BUDGET
    seat = helper.create_visual_agent('u-x9', 'p-x9')[0]
    chain = next(h.__self__ for h in seat.hook_lists['process_all_messages_before_reply']
                 if hasattr(getattr(h, '__self__', None), '_transforms'))
    limiter = next(t for t in chain._transforms if type(t).__name__ == 'TokenLimiter')
    history = [{'role': 'assistant', 'name': 'visual_agent',
                'content': ('m%d ' % i) + 'word ' * 150} for i in range(40)]
    kept = limiter.apply_transform(copy.deepcopy(history))
    total = sum(count_text_tokens(m['content']) for m in kept)
    assert 0 < total <= AUTOGEN_MESSAGE_TOKEN_BUDGET
    assert len(kept) < len(history)


#: Each old free function and the ContextFit method that took its place.
MOVED = {
    '_trim_to_budget': 'trim_to_budget',
    '_truncate_msg_content': 'truncate_msg_content',
    '_msg_with_text': '_msg_with_text',
    '_middle_cut': 'middle_cut',
    '_truncate_tool_call_arguments': '_truncate_tool_call_arguments',
    '_chars_for_tokens': 'chars_for_tokens',
    'must_keep_head': 'must_keep_head',
    'newest_order_head': 'newest_order_head',
    'reports_in': 'reports_in',
    'report_lead': 'report_lead',
    '_report_led_cut': '_report_led_cut',
    'report_message_chars': 'report_message_chars',
    'keep_head_cut': 'keep_head_cut',
    'ensure_user_turn': 'ensure_user_turn',
    '_compact_tool_schema': 'compact_tool_schema',
    '_strip_pointers': 'strip_pointers',
    '_drop_units': '_drop_units',
}


@pytest.mark.parametrize('old_name,new_name', sorted(MOVED.items()))
def test_the_old_free_function_is_gone(old_name, new_name):
    assert callable(getattr(lol.ContextFit, new_name))
    assert not hasattr(lol, old_name)
    with pytest.raises(ImportError):
        exec('from core.llm_outbound_logger import %s' % old_name, {})


@pytest.mark.parametrize('reader', [
    '_get_budget_per_slot', '_server_prompt_tokens', '_measured_margin',
    '_message_budget', '_schema_room', 'output_token_budget', 'prompt_token_room',
    'schema_token_room', 'turn_message_room', 'request_message_room'])
def test_the_budget_readers_stay_module_functions(reader):
    assert callable(getattr(lol, reader))
