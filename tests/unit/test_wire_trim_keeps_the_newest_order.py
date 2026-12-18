"""A cut keeps the CURRENT order, not only the oldest one.

Live 2026-10-28 21:32, desktop agent 54 ("Teach Yourself") answering a Redmi
Pad turn; llm_outbound.jsonl rows 85-106 (the POST-trim wire bodies) and the
elided text saved beside them.  Action 3 names save_data_in_memory.  The
agent never called it: the FABRICATED-COMPLETE gate refused its claimed
completion three times, re-steered, then gave up (143 s).  In the 9 requests
the tool-carrying seats made during action 3:

  * 7 carried "Perform this action -> Action #3" only inside a user turn the
    ROLE-ORDER-GUARD had merged after User's Action #1 order (joined with a
    blank line, User's name kept).  The cut kept that turn's head through the
    FIRST "follow these steps:" -- Action #1's order -- and elided the rest,
    Action #3's order with it.  The model repeated Action #1's calls
    (get_user_id, get_data_by_key) and send_message_to_user.
  * 1 (the Assistant seat, 21:33:27) carried no Action #3 order at all: the
    seats' token limiter dropped ChatInstructor's dispatch before the wire.
    The protected set keeps the current order since 2f407f3de (the same
    drop, measured again 2026-11-01 on the TTS provisioning goal; see
    tests/unit/test_limiters_keep_the_current_order.py), but only while the
    order leads its own turn: once the ROLE-ORDER-GUARD has merged it behind
    a verdict, as at 21:33:14 above, the wire trim can still drop that turn
    (review of 2f407f3de, finding 2; open).  The owner's
    2026-10-28 note stands: what to protect "should ideally be learnt by
    the auto evolve loop".
  * 1 (21:33:14) carried it, merged after a verdict as that turn's first
    order; the model started on it (get_user_id).

Owner 2026-10-28: "oldest shd be trimmed not latest appended".  Pinned here,
in the one rule both cuts share (core.llm_outbound_logger):
  1. a cut user turn that holds several orders keeps its newest order's
     marker whole, as well as its first one's (the user's words); the older
     text between them is what goes
  2. a turn holding one order is cut exactly as before

Live 17 Dec 2026, the 4B on an 8,192-token window: the newest order was cut
on 148 of 394 calls and the system prompt on 352, because the 26-tool menu a
send step carried took 3,521 tokens.  Pinned at the end, through the real
schema fit and this trim:
  3. with the menu fitted to a step that names its tool, the system prompt
     and the order go out whole; with the whole menu the same body is cut

    python -m pytest tests/unit/test_wire_trim_keeps_the_newest_order.py -q
"""
import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

import core.llm_outbound_logger as lol  # noqa: E402
from core.constants import (  # noqa: E402
    ACTION_STEPS_SEPARATOR, WIRE_TRIM_MARKER, WIRE_TRIM_SAFETY_MARGIN_TOKENS)
from tests.unit.test_create_loop_end_to_end import create_env  # noqa: E402,F401  (fixture)
from tests.unit.test_reel_tools_wired_both_pipelines import (  # noqa: E402,F401  (fixture)
    schema, seats)

_MAX_TOKENS = 64
_WORDS = 'What is evaporation in one sentence'


@pytest.fixture(autouse=True)
def _no_server_to_ask(monkeypatch):
    """No test here asks a running llama-server what it would bill: a body
    about to be cut is sized with the fixed margin, as where there is no
    server.  The one test that needs the server's answer gives its own."""
    monkeypatch.setattr(lol, '_server_prompt_tokens', lambda body: None)


def _order(n, what, words=None, n_steps=60):
    """``(head, turn)``: a dispatch as reuse_recipe._build_reuse_action_message
    writes it -- marker, the user's words on the opening turn only, the
    separator, the steps."""
    head = 'Perform this action -> Action #%d:%s' % (n, what)
    if words:
        head += '\n\n' + words
    steps = '[' + ', '.join(
        "{'step %d.%d': {'tool_name': 'get_data_by_key', 'code': ''}}" % (n, i)
        for i in range(n_steps)) + ']'
    return head + ACTION_STEPS_SEPARATOR, head + ACTION_STEPS_SEPARATOR + steps


A1_HEAD, A1 = _order(1, 'Call get_user_id, then get_data_by_key with the key '
                        "teach.<that user id> to read this learner's saved "
                        'progress.', _WORDS)
A2_HEAD, A2 = _order(2, "Write this turn's reply to the learner.")
A3_HEAD, A3 = _order(3, 'Call save_data_in_memory with the key teach.<that '
                        "same user id> to save this learner's updated "
                        'progress after the reply.')


def _verdict(n):
    return ('{"status": "completed", "action": "action %d", "action_id": %d, '
            '"message": "done"}' % (n, n))


_STEER = ('Action 3 is NOT complete: the tool(s) save_data_in_memory did not '
          'produce a real result. @Helper call save_data_in_memory now with '
          'real arguments and report the actual returned result verbatim.')


def _merged(*parts):
    # The ROLE-ORDER-GUARD's coalesce (hartos.helper ToolMessageHandler):
    # consecutive user turns joined by a blank line, the first one's name kept.
    return '\n\n'.join(parts)


def _system():
    return {'role': 'system', 'content': 'You are a helpful tutor. ' * 40}


def _call(cid, name):
    return {'role': 'assistant', 'content': None,
            'tool_calls': [{'id': cid, 'type': 'function',
                            'function': {'name': name, 'arguments': '{}'}}]}


def _result(cid, text):
    return {'role': 'tool', 'tool_call_id': cid, 'content': text}


def _trim(msgs, budget, monkeypatch):
    per_slot = budget + _MAX_TOKENS + WIRE_TRIM_SAFETY_MARGIN_TOKENS
    monkeypatch.setattr(lol, '_get_budget_per_slot', lambda: per_slot)
    out, _, n_cut, _, est_after, got = lol.ContextFit.trim_to_budget(
        {'model': 'llama', 'messages': msgs, 'max_tokens': _MAX_TOKENS})
    assert n_cut > 0, 'fixture failed to force a cut'
    return out['messages'], est_after, got


def _text(msg):
    # The note that explains a pointer is a message of its own, never part
    # of another's text (test_wire_trim_elided_pointers.py).
    return str(msg.get('content') or '')


# ── 1. the merged turn keeps its newest order ───────────────────────────

def test_the_live_merged_turn_keeps_the_current_order(monkeypatch):
    """Row 10's shape (Helper seat, 21:33:21): [system, User's turn merged
    from Action #1's order, a verdict, Action #2's order, a verdict and
    Action #3's order, the call and result, the verdict + steer]."""
    user = {'role': 'user', 'name': 'User',
            'content': _merged(A1, _verdict(1), A2, _verdict(2), A3)}
    msgs = [_system(), user, _call('c1', 'get_user_id'), _result('c1', '42'),
            {'role': 'user', 'name': 'StatusVerifier',
             'content': _merged(_verdict(3), _STEER)}]
    out, est_after, budget = _trim(msgs, 900, monkeypatch)
    kept = _text(next(m for m in out if m.get('name') == 'User'))
    assert kept.startswith(A1_HEAD), "the user's words were cut: %r" % kept[:200]
    assert A3_HEAD in kept, (
        'the current order (Action #3) was cut and only the oldest one '
        '(Action #1) survived: %r' % kept)
    assert kept.index(A1_HEAD) < kept.index(A3_HEAD)
    assert A2_HEAD not in kept, 'an older order outlived the cut'
    assert est_after <= budget


def test_the_newest_order_is_kept_whatever_the_room(monkeypatch):
    """Like the words: kept whole even when the room is smaller, and the
    request reported over budget, never cut through the order."""
    user = {'role': 'user', 'name': 'User',
            'content': _merged(A1, _verdict(1), A2, _verdict(2), A3)}
    out, _, _ = _trim([_system(), user], 120, monkeypatch)
    kept = _text(next(m for m in out if m.get('name') == 'User'))
    assert kept.startswith(A1_HEAD) and A3_HEAD in kept, kept


def test_the_newest_end_still_closes_the_turn(monkeypatch):
    """The tail is still the turn's newest text, after the newest order."""
    user = {'role': 'user', 'name': 'User',
            'content': _merged(A1, _verdict(1), A2, _verdict(2), A3) + 'LAST'}
    out, _, _ = _trim([_system(), user], 900, monkeypatch)
    kept = _text(next(m for m in out if m.get('name') == 'User'))
    assert kept.endswith('LAST'), kept[-120:]
    assert kept.index(A3_HEAD) < kept.rindex('LAST')


# ── 2. one order: the cut is the one it always was ──────────────────────

def test_a_turn_with_one_order_is_cut_as_before():
    """ContextFit.keep_head_cut is the shared cut; with one order it keeps the head
    and the tail and nothing else."""
    turn = A1 + 'LAST'
    keep = lol.ContextFit.must_keep_head(turn, 'user')
    assert keep == len(A1_HEAD)
    assert (lol.ContextFit.keep_head_cut(turn, keep, 40, WIRE_TRIM_MARKER)
            == turn[:keep] + WIRE_TRIM_MARKER + turn[-40:])


def test_an_order_already_inside_the_tail_is_not_kept_twice():
    turn = _merged(A1, _verdict(1), A3)
    keep = lol.ContextFit.must_keep_head(turn, 'user')
    tail = len(turn) - turn.index(A3_HEAD) + 10
    out = lol.ContextFit.keep_head_cut(turn, keep, tail, WIRE_TRIM_MARKER)
    assert out.count(A3_HEAD) == 1
    assert out == turn[:keep] + WIRE_TRIM_MARKER + turn[-tail:]


def test_the_shared_cut_keeps_both_orders():
    """ContextFit.keep_head_cut is the ONE cut the wire trim and the seats' token
    limiter make of a dispatch turn; the newest order survives it."""
    turn = _merged(A1, _verdict(1), A2, _verdict(2), A3) + 'LAST'
    keep = lol.ContextFit.must_keep_head(turn, 'user')
    out = lol.ContextFit.keep_head_cut(turn, keep, 0, WIRE_TRIM_MARKER)
    assert out.startswith(A1_HEAD) and A3_HEAD in out, out
    assert A2_HEAD not in out
    assert len(out) < len(turn)


def test_the_prefix_is_the_one_the_producer_writes():
    """reuse_recipe keeps its own literal (its extract-and-exec tests need
    its constants literal, as with _REUSE_AGENT_MENTIONS); pinned equal to
    the one the trim reads, so a reworded dispatch cannot leave the trim
    looking for the old marker."""
    import ast
    from core.constants import ACTION_DISPATCH_PREFIX
    path = os.path.join(os.path.dirname(__file__), '..', '..', 'hartos',
                        'reuse_recipe.py')
    tree = ast.parse(open(path, encoding='utf-8').read())
    found = [ast.literal_eval(node.value) for node in ast.walk(tree)
             if isinstance(node, ast.Assign)
             and any(getattr(t, 'id', None) == '_REUSE_ACTION_MESSAGE_PREFIX'
                     for t in node.targets)]
    assert found == [ACTION_DISPATCH_PREFIX]


# ── 3. the menu a step carries decides whether its order goes out whole ──

#: The 4B's window on the owner's desktop, one slot, and the max_tokens its
#: agent calls name (live 17 Dec 2026).
_SLOT = 8192
_SEND_MAX_TOKENS = 2048
#: The most the server was measured to count above the wire
#: (core.llm_outbound_logger._PROMPT_OVERHEAD_TOKENS's note).  The server
#: stood in for here answers with that, the least room it ever left.
_SERVER_OVER = 407
#: The Assistant's prompt that day: 15,912 to 16,959 characters, 3,585 to
#: 3,867 tokens by the wire's count (19 uncut copies, rv_windowfit_design).
_PROMPT_CHARS = 16000
_PROMPT_TOKENS = (3585, 3867)
_ORDER_CHARS = 528

_PROMPT_RULES = (
    "{n}. You are the Assistant of this agent; the Helper runs a tool when "
    "you tag it with @Helper and names the tool it ran in its reply.\n"
    "    ➜ To save something for later call \"save_data_in_memory\" with a "
    "key such as {{'notes.<topic>': '<value>'}}; read \"get_saved_metadata\" "
    "first so a key that exists is not written twice.\n"
    "    ➜ Reply to the person only with send_message_to_user(text=\"...\", "
    "avatar_id=\"\", should_speak=true); never print the reply as plain "
    "text, and never tell the person their user_id ({n}{n}0{n}).\n"
    "    ➜ When the step is done answer with "
    "{{\"status\": \"completed\", \"action\": \"action {n}\", "
    "\"action_id\": {n}, \"message\": \"<what was done>\"}} and nothing "
    "else; if it cannot be done say why in \"message\" and set \"status\" "
    "to \"error\".\n"
    "    Speak to the person the way a patient friend would, in the language "
    "they wrote or spoke in, and keep each reply to what they asked. When "
    "something they said can be read two ways, ask one short question "
    "before you act on it. Do not repeat what was already said earlier in "
    "the conversation, and do not describe your own steps to them; they "
    "see the reply, not the work behind it. When a step gives you nothing "
    "to say, say nothing rather than fill the silence. Stay with the goal "
    "of this agent and with the action you were given, finish it before "
    "you start on the next one, and leave the choice of what comes after "
    "to the one who gives the actions out.\n")


def _assistant_prompt():
    """A prompt of the live one's size and kind: numbered rules, tool names,
    JSON shapes.  Never a run of one word, which the tokenizer would count
    far below what the real prompt costs."""
    text, n = 'You are a helpful agent on this computer.\n', 1
    while len(text) < _PROMPT_CHARS:
        text += _PROMPT_RULES.format(n=n)
        n += 1
    return text[:_PROMPT_CHARS]


def _send_order():
    """The order of a step that names the send tool, as the live turn's:
    marker, the person's two typed characters, the separator, the step."""
    head = ('Perform this action -> Action #1:Greet the person and answer '
            'what they said, in their language.\n\nhi' + ACTION_STEPS_SEPARATOR)
    step = ("[{'step 1.0': {'tool_name': 'send_message_to_user', "
            "'code': '', 'description': '%s'}}]")
    fill = ('Write the reply in one or two short sentences and send it with '
            'the send tool; keep to what the person asked. ' * 8)
    room = _ORDER_CHARS - len(head) - len(step % '')
    return head + step % fill[:room]


def test_a_send_steps_fitted_menu_sends_the_prompt_and_the_order_whole(
        seats, monkeypatch):
    """Row 0 of the live typed 'hi' turn: [system, the order].  The same
    body is sent twice through the real trim, once with the whole menu and
    once with the menu the real fit leaves a step that names the send tool.
    Only the menu differs, so the menu is what cuts.

    The menu is the Assistant's own, as the product's REUSE constructor
    builds it (the ``seats`` harness): the real schemas at their real size,
    so a tool added to the leg's registration is in this test too.  Uniform
    stubs would fit at any menu size."""
    from core.agent_tool_menu import ASK_PERSON_TOOL, fit_schema_to_ctx
    from core.token_utils import count_tokens_for_messages
    monkeypatch.setattr(lol, '_get_budget_per_slot', lambda: _SLOT)
    monkeypatch.setattr(
        lol, '_server_prompt_tokens',
        lambda body: (count_tokens_for_messages(body['messages'], None)
                      + lol._schema_tokens(body) + _SERVER_OVER))

    assistant = seats('reuse').assistant
    whole_menu = copy.deepcopy(assistant.llm_config['tools'])
    kept = {'send_message_to_user', ASK_PERSON_TOOL, 'get_data_by_key'}
    assert kept | {'request_tools'} < schema(assistant), (
        'the premise: the built seat carries more than a send step keeps')

    prompt, order = _assistant_prompt(), _send_order()
    assert len(prompt) == _PROMPT_CHARS and len(order) == _ORDER_CHARS
    prompt_tokens = count_tokens_for_messages(
        [{'role': 'system', 'content': prompt}], None)
    assert _PROMPT_TOKENS[0] <= prompt_tokens <= _PROMPT_TOKENS[1], (
        'the fixture prompt costs %d tokens, outside what the live one '
        'cost (%d to %d)' % ((prompt_tokens,) + _PROMPT_TOKENS))

    def _sent(tools):
        body = {'model': 'llama', 'max_tokens': _SEND_MAX_TOKENS,
                'messages': [{'role': 'system', 'content': prompt},
                             {'role': 'user', 'name': 'User',
                              'content': order}],
                'tools': copy.deepcopy(tools)}
        out, n_dropped, n_cut_chars, _, _, _ = lol.ContextFit.trim_to_budget(body)
        return out['messages'], n_dropped, n_cut_chars

    # The whole menu, as every step carried it: the body is cut.
    whole_tokens = lol._schema_tokens({'tools': whole_menu})
    cut, _, n_cut_chars = _sent(whole_menu)
    assert n_cut_chars > 0, (
        'the whole %d-token menu left this body uncut: the fixture is not '
        'the live shape' % whole_tokens)
    assert _text(cut[0]) != prompt, 'the system prompt was expected to be cut'

    # The menu the per-action door leaves a step that names the send tool
    # (its protect set on a typed turn; pinned through the door in
    # test_a_step_that_names_its_tools_carries_those.py).
    fit_schema_to_ctx(assistant, protect=kept, turn_protect=True,
                      step_names_tools=True)
    assert schema(assistant) == kept | {'request_tools'}
    fitted = assistant.llm_config['tools']
    fitted_tokens = lol._schema_tokens({'tools': fitted})
    whole, n_dropped, n_cut_chars = _sent(fitted)
    assert (n_dropped, n_cut_chars) == (0, 0), (
        'a send step still carries %d tools, %d tokens of the %d the whole '
        'menu costs, and its body was cut by %d characters'
        % (len(fitted), fitted_tokens, whole_tokens, n_cut_chars))
    assert [_text(m) for m in whole] == [prompt, order]
