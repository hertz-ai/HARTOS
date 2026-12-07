"""One dropper per path, and every turn gets the history its window allows.

D6 round 2, commit (b).  Design: D:/claude_scratch/99c39a1e/d6r2/design.md
sections 3 and 9; review d6r2/design_review.md C1-C6.  Owner 2026-12-05
(binding): "in the name of kv cache reuse we shd not compromise on
conversation quality as well."

Before this change two droppers cut one body.  The seats' fixed window came
first (hartos.helper's history_limiter, 50 messages, and token_limiter, 2,500
tokens newest first, 1,000 a message).  Then the wire's drop
(ContextFit.trim_to_budget, W1) fitted it to the live window.  On a turn served
only by the local llama-server the seat window threw away history the window
had room for, and the old report turns the wire keeps on purpose
(trim_to_budget's carriers: a finished action's verdict, the only record of its
result).

Pinned here, on the real code.  The tests use real ContextFit, real autogen
transforms, the real ToolMessageHandler and the real wire trim.  Only the
boundary is stood in for: the served window (_get_budget_per_slot), the port
registry (_target_ports), the server's own token count (_server_prompt_tokens)
and the elided store's folder.

  1. An all-local seat passes a history that fits one slot whole.  This holds
     through ContextFit.seat_window and through the visual leg's real chain.
  2. An all-local seat over one slot removes only what the wire would drop
     anyway.  The protected set and every report the wire keeps survive it,
     and the wire's final body keeps at least what it keeps of the whole
     history.  Pinned on the turns as reuse posts them: the StatusVerifier's
     verdict and ChatInstructor's next order as two turns (555 of 555 in the
     live seat dumps, review rv_d6b2), and a verdict followed by the person's
     next request.  The ROLE-ORDER-GUARD (ToolMessageHandler) joins each pair
     into one turn, and the wire judges the joined turn, so both sides of
     each comparison run through ToolMessageHandler.
  3. A bundled tool reply's results are capped on every turn (C3).  The seat
     counts what autogen sends of the reply, so the parent's long 'content'
     does not push out the history.  A bundled reply leaves with its call.
  4. Hosted, [hosted, local] and the speaker-selection views are unchanged.
     Their output equals what hartos.helper's limiters gave at e3ebac097
     (tests/fixtures/seat_window_head_outputs.json, captured from those
     limiters at that commit).
  5. W1 still drops the minimum (owner 12-05: no checkpoint grid), and it
     counts the body a bounded number of times: not once per drop, nor once
     per cut or room given back when the drop cannot fit the body.
  6. The seat chain and the wire encode each text once (counted_once): in
     one call, and across the calls of a turn, which carry the turn's counts
     (with_llm_context); nothing is kept past the turn.  The token limiter's
     get_logs line is autogen's own, from autogen's counts, each text counted
     once per turn and never answered by core.token_utils' counts.

    python -m pytest tests/unit/test_one_dropper_keeps_the_prompt_start.py -q
"""
import collections
import copy
import json
import re
from pathlib import Path

import pytest

pytest.importorskip('autogen')

import core.llm_outbound_logger as lol  # noqa: E402
from core.constants import (  # noqa: E402
    ACTION_DISPATCH_PREFIX, ACTION_STEPS_SEPARATOR, AUTOGEN_HISTORY_LIMIT,
    AUTOGEN_MESSAGE_TOKEN_BUDGET, AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE)

FIXTURE = (Path(__file__).resolve().parents[1] / 'fixtures'
           / 'seat_window_head_outputs.json')

#: The served window in every test: 8,192 tokens a slot.
PER_SLOT = 8192
#: The request's own max_tokens, so the wire's budget is fixed:
#: 8,192 - 512 - WIRE_TRIM_SAFETY_MARGIN_TOKENS (2,816) = 4,864.
MAX_TOKENS = 512
LOCAL_PORT = 18082
LOCAL = [{'model': 'qwen', 'base_url': 'http://127.0.0.1:%d/v1' % LOCAL_PORT,
          'api_key': 'none'}]
HOSTED = [{'model': 'gpt-4o', 'base_url': 'https://api.example.com/v1',
           'api_key': 'none'}]
SYSTEM = {'role': 'system', 'content': 'You are the reuse assistant. ' * 6}

#: The create and reuse seats' window (create_recipe.py and reuse_recipe.py
#: context_handling and select_speaker_transforms).
SEAT = dict(max_messages=AUTOGEN_HISTORY_LIMIT, keep_first_message=True,
            max_tokens=AUTOGEN_MESSAGE_TOKEN_BUDGET,
            max_tokens_per_message=AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE, min_tokens=0)
#: The role group's speaker-selection view (reuse_recipe.py).
ROLE_VIEW = dict(max_messages=5, keep_first_message=False, max_tokens=3000,
                 max_tokens_per_message=500, min_tokens=300)
#: name -> (window, config list the seat reads or None, turn_window).  A
#: view reads no config list.
KINDS = {
    'hosted': (SEAT, HOSTED, True),
    'mixed': (SEAT, HOSTED + LOCAL, True),
    'view': (SEAT, None, False),
    'role_view': (ROLE_VIEW, None, False),
}
_TAG = re.compile(r'msg#(\d+)')
#: A report's last headline (_verdict): present only while its report is.
_REPORT_MARK = re.compile(r'feed(\d+) story 11 ')


def _pin_window(monkeypatch, store):
    """The window pinned, the llm port known, the server's own count
    unreachable (the fixed margin), the elided store in ``store``."""
    import core.cache_loaders as cl
    monkeypatch.setattr(lol, '_get_budget_per_slot', lambda: PER_SLOT)
    monkeypatch.setattr(lol, '_target_ports', lambda: {LOCAL_PORT})
    monkeypatch.setattr(lol, '_server_prompt_tokens', lambda body: None)
    monkeypatch.setattr(cl, 'AGENT_DATA_DIR', str(store))


@pytest.fixture
def window(monkeypatch, tmp_path):
    """_pin_window, the call acting for user u1."""
    _pin_window(monkeypatch, tmp_path)
    token = lol._user_id_var.set('u1')
    yield monkeypatch
    lol._user_id_var.reset(token)


# ── building the seat and running it ────────────────────────────────────

def _seat(limits, config_list, turn_window):
    """The seat's two limiters, as a registration builds them
    (ContextFit.seat_window), reading ``config_list`` as the turn's model
    list, or nothing for a view."""
    kw = dict(limits, turn_window=turn_window)
    if config_list is not None:
        kw['config_list'] = lambda: config_list
    return lol.ContextFit.seat_window(**kw)


def _local_seat():
    """The create/reuse seat on a node served only by its llama-server."""
    return _seat(SEAT, LOCAL, True)


def _run(limiters, history):
    """What the seat hands on: autogen's own TransformMessages chain of the
    limiters, as TransformMessages.add_to_agent runs it before a reply."""
    from autogen.agentchat.contrib.capabilities.transform_messages import TransformMessages
    return TransformMessages(transforms=list(limiters))._transform_messages(
        copy.deepcopy(history))


def _handled(messages):
    """What the seat's chain hands on after its limiters: the real
    ToolMessageHandler (create_recipe and reuse_recipe register it after
    seat_window's two), whose ROLE-ORDER-GUARD joins consecutive same-role
    turns.  It logs through Flask's current_app, so it runs in an app
    context, as it does in the server."""
    from autogen.agentchat.contrib.capabilities.transform_messages import TransformMessages
    from flask import Flask
    from hartos.helper import ToolMessageHandler
    with Flask('test_one_dropper').app_context():
        return TransformMessages(transforms=[ToolMessageHandler()], verbose=False
                                 )._transform_messages(copy.deepcopy(messages))


def _wire(messages):
    """The wire trim's body for a request carrying what autogen sends of
    ``messages`` after the system message, and its budget."""
    body = {'model': 'llama', 'messages': [dict(SYSTEM)] + copy.deepcopy(_sent(messages)),
            'max_tokens': MAX_TOKENS}
    out = lol.ContextFit.trim_to_budget(body)
    return out[0]['messages'], out[5]


def _both_paths(history):
    """``(wire alone, seat then wire, what the seat handed on, budget)``.
    The wire alone: ToolMessageHandler, then the wire.  Seat then wire: the
    all-local seat, ToolMessageHandler, then the wire.  The seat runs first,
    so no seat record the guard writes on the other path (note_merged_seats)
    is there before the seat judges."""
    seated = _run(_local_seat(), history)
    final, _ = _wire(_handled(seated))
    whole, budget = _wire(_handled(history))
    return whole, final, seated, budget


def _sent(messages):
    """What autogen 0.2.37 sends of ``messages``
    (ConversableAgent._generate_oai_reply_from_client): a reply that carries
    tool_responses goes out as those responses, and a role='tool' parent's
    own content is not sent."""
    out = []
    for m in messages:
        responses = m.get('tool_responses') or []
        if responses:
            out += responses
            if m.get('role') != 'tool':
                out.append({k: v for k, v in m.items() if k != 'tool_responses'})
        else:
            out.append(m)
    return out


def _tokens(messages):
    from core.token_utils import count_tokens_for_messages
    return count_tokens_for_messages(_sent(messages))


def _tags(messages):
    """The ``msg#N`` tag each message carries, in order."""
    found = (_TAG.search(m.get('content') or '') for m in messages
             if isinstance(m.get('content'), str))
    return [int(t.group(1)) for t in found if t]


def _marks(messages):
    """Every ``msg#N`` tag and report mark (``feedN``) the messages carry,
    a turn the ROLE-ORDER-GUARD joined from several included."""
    out = set()
    for m in messages:
        text = m.get('content') if isinstance(m.get('content'), str) else ''
        out |= {int(t) for t in _TAG.findall(text)}
        out |= {'feed' + r for r in _REPORT_MARK.findall(text)}
    return out


# ── histories ───────────────────────────────────────────────────────────

def _text(i, words):
    return 'msg#%d ' % i + 'alpha ' * words


def _chat(first, n, words):
    """``n`` group-chat turns tagged from ``first``: the Assistant's replies
    and the StatusVerifier's turns (a seat receives the latter as role
    'user')."""
    return [{'role': 'assistant', 'name': 'Assistant', 'content': _text(i, words)}
            if i % 2 else
            {'role': 'user', 'name': 'StatusVerifier', 'content': _text(i, words)}
            for i in range(first, first + n)]


def _task():
    return {'role': 'user', 'name': 'User',
            'content': 'msg#0 Summarise the two pages for me.'}


def _order(n, words, steps):
    return '%s%d: Fetch the feed\n\n%s%s%s' % (
        ACTION_DISPATCH_PREFIX, n, words, ACTION_STEPS_SEPARATOR, steps)


def _verdict(action):
    """The StatusVerifier's verdict on action ``action``: the report a later
    step reads (ContextFit.reports_in), twelve headlines with links."""
    return json.dumps({
        'status': 'completed', 'action': 'Fetch feed %d' % action, 'action_id': action,
        'message': 'Top headlines: ' + ' | '.join(
            'feed%d story %d https://example.com/%d/%d' % (action, k, action, k)
            for k in range(12))})


def _next_order(action, tag, words):
    return _order(action + 1, '%s (msg#%d)' % (words, tag),
                  "[{'step 1': 'read the page and keep every row'}]")


def _report_turn(action, tag, words):
    """Action ``action``'s verdict and the next order in one turn."""
    return {'role': 'user', 'name': 'ChatInstructor',
            'content': _verdict(action) + '\n\n' + _next_order(action, tag, words)}


def _report_turns(action, tag, words):
    """Action ``action``'s verdict and the next order as reuse posts them:
    the StatusVerifier's turn, then ChatInstructor's (reuse_recipe
    chat_instructor.initiate_chat with _build_reuse_action_message).  The
    ROLE-ORDER-GUARD joins the two into the turn _report_turn builds."""
    return [{'role': 'user', 'name': 'StatusVerifier', 'content': _verdict(action)},
            {'role': 'user', 'name': 'ChatInstructor',
             'content': _next_order(action, tag, words)}]


def _reports_history():
    """A history over one slot by more than the wire's room: the person's
    task, 21 old turns, action 1's report (order msg#30), 61 turns, action
    2's report and the current order (msg#100), 4 turns and the newest
    reply.  Every report follows an Assistant turn, as in a live run."""
    return ([_task()] + _chat(1, 21, 150)
            + _report_turns(1, 30, 'Read the Verge.') + _chat(31, 61, 150)
            + _report_turns(2, 100, 'Combine the two feeds.') + _chat(101, 4, 150)
            + [{'role': 'assistant', 'name': 'Assistant',
                'content': _text(199, 150)}])


def _request_history():
    """A history over one slot whose old verdict is followed by the
    person's next request (msg#5).  The ROLE-ORDER-GUARD joins the two and
    records the person's seat on the joined turn (note_merged_seats), so the
    wire protects the verdict as part of the task turn."""
    return ([_task()] + _chat(1, 3, 150)
            + [{'role': 'user', 'name': 'StatusVerifier', 'content': _verdict(1)},
               {'role': 'user', 'name': 'User',
                'content': 'msg#5 Now compare it with what you found before.'}]
            + _chat(7, 81, 150))


def _bundle(call_ids, rows):
    """An Assistant's tool calls and autogen's one role='tool' reply to them:
    every result in tool_responses, all of them joined in its content."""
    call = {'role': 'assistant', 'name': 'Assistant', 'content': None,
            'tool_calls': [{'id': c, 'type': 'function',
                            'function': {'name': 'search_long_term_memory',
                                         'arguments': '{}'}} for c in call_ids]}
    results = ['%s result ' % c + 'row alpha ' * rows for c in call_ids]
    reply = {'role': 'tool', 'name': 'Assistant', 'content': '\n\n'.join(results),
             'tool_responses': [{'tool_call_id': c, 'role': 'tool', 'content': r}
                                for c, r in zip(call_ids, results)]}
    return call, reply


def _reported_actions():
    """60 actions, each a tool call, its result and its report turn, then the
    newest reply: far over the budget, and the newest report turns the wire
    keeps (trim_to_budget's carriers) do not fit beside each other whole, so
    the wire cuts them."""
    history = [_task()]
    for a in range(1, 61):
        history += [{'role': 'assistant', 'name': 'Assistant', 'content': None,
                     'tool_calls': [{'id': 'c%d' % a, 'type': 'function',
                                     'function': {'name': 'crawl', 'arguments': '{}'}}]},
                    {'role': 'tool', 'tool_call_id': 'c%d' % a,
                     'content': 'msg#%d page ' % a + 'row ' * 40},
                    _report_turn(a, 1000 + a, 'Read feed %d.' % (a + 1))]
    history.append({'role': 'assistant', 'name': 'Assistant', 'content': _text(999, 20)})
    return history


def _seat_cases():
    """name -> a history that every seat window cuts: the cases whose
    hosted, mixed and view outputs are pinned (FIXTURE)."""
    goal = {'role': 'user', 'name': 'User',
            'content': 'msg#0 Goal: ' + ' '.join('step %d do the work' % k
                                               for k in range(400))}
    call, reply = _bundle(['call_a', 'call_b'], 900)
    long_chat = [goal] + _chat(1, 70, 100) + [call, reply] + _chat(71, 3, 60)
    dispatch = ([{'role': 'user', 'name': 'User',
                  'content': _order(1, 'Read BBC World and send me the top story (msg#0).',
                                    "[" + ', '.join("{'step %d': 'crawl the page'}" % k
                                                    for k in range(300)) + "]")}]
                + _chat(1, 30, 120) + [_report_turn(1, 31, 'Read the Verge.')]
                + _chat(32, 8, 120))
    call2, reply2 = _bundle(['call_c'], 200)
    opens_on_tool = [_task()] + _chat(1, 60, 50) + [call2, reply2]
    return {'long_chat': long_chat, 'dispatch_turn': dispatch,
            'opens_on_tool': opens_on_tool}


# ── 1. an all-local seat passes what fits the slot whole ────────────────

def test_an_all_local_seat_passes_a_history_that_fits_the_slot_whole(window):
    """60 turns, about 5,100 tokens, in an 8,192-token slot.  The window
    has room for all of it, so the seat removes nothing and cuts nothing.
    The fixed window kept 50 turns and 2,500 tokens of them."""
    history = [_task()] + _chat(1, 59, 80)
    assert AUTOGEN_MESSAGE_TOKEN_BUDGET < _tokens(history) < PER_SLOT

    kept = _run(_local_seat(), history)

    assert kept == history


def test_the_visual_legs_chain_on_an_all_local_list_passes_the_history_whole(window):
    """The visual leg's own registration (hartos.helper.create_visual_agent)
    reads the turn's model list (helper.get_llm_config), so on a node served
    only by its llama-server it passes a history that fits whole too."""
    import hartos.helper as helper
    window.setattr(helper, 'config_list', LOCAL)
    seat = helper.create_visual_agent('u-d6b', 'p-d6b')[0]
    chain = next(h.__self__ for h in seat.hook_lists['process_all_messages_before_reply']
                 if hasattr(getattr(h, '__self__', None), '_transforms'))
    limiters = [t for t in chain._transforms
                if type(t).__name__ in ('HistoryLimiter', 'TokenLimiter')]
    assert len(limiters) == 2, [type(t).__name__ for t in chain._transforms]
    history = [{'role': 'assistant', 'name': 'visual_agent', 'content': _text(i, 150)}
               for i in range(40)]
    assert AUTOGEN_MESSAGE_TOKEN_BUDGET < _tokens(history) < PER_SLOT

    assert _run(limiters, history) == history


# ── 2. over the slot: only what the wire drops anyway ───────────────────

def test_the_seat_keeps_an_old_report_the_wire_keeps(window):
    """Owner 12-05 (design section 9): the wire keeps action 1's report, far
    back in a history over the slot.  It is the StatusVerifier's verdict,
    which the ROLE-ORDER-GUARD joins to ChatInstructor's next order (msg#30)
    into a turn the wire's drop keeps (trim_to_budget's carriers).  The
    seat's bound keeps both halves, so the wire still finds the report.  The
    fixed window dropped it, and the combine step answered without action
    1's headlines (the live failure of 2026-11-29 that the carriers fix)."""
    history = _reports_history()
    assert _tokens(history) > PER_SLOT

    whole, final, seated, _budget = _both_paths(history)

    assert {'feed1', 30} <= _marks(whole), 'premise: the wire alone keeps the old report'
    assert {'feed1', 30} <= _marks(seated), sorted(_marks(seated), key=str)
    report = [m['content'] for m in final if 'msg#30' in (m.get('content') or '')]
    assert report and 'feed1 story 11 https://example.com/1/11' in report[0], report


def test_the_seat_removes_only_what_the_wire_drops_anyway(window):
    """Every report and protected turn the wire alone keeps survives the
    seat path: the person's task (msg#0), both reports with their orders
    (msg#30, the current order msg#100), the newest user turn (msg#104) and
    the newest reply (msg#199).  Every turn the seat removes is one the wire
    removes from the whole history, and the wire's final body keeps every
    turn it keeps of the whole history.  The seat still bounds: it removes
    something, and it keeps more than the old 2,500-token window."""
    history = _reports_history()

    whole, final, seated, budget = _both_paths(history)

    must = {0, 'feed1', 30, 'feed2', 100, 104, 199}
    assert must <= _marks(whole), 'premise: %s' % sorted(must - _marks(whole), key=str)
    assert must <= _marks(final), sorted(must - _marks(final), key=str)
    removed_by_seat = _marks(history) - _marks(seated)
    removed_by_wire = _marks(history) - _marks(whole)
    assert removed_by_seat, 'the seat passed a history over the slot whole'
    assert removed_by_seat <= removed_by_wire, sorted(removed_by_seat - removed_by_wire,
                                                      key=str)
    assert _marks(final) >= _marks(whole), sorted(_marks(whole) - _marks(final), key=str)
    assert _tokens(seated) > AUTOGEN_MESSAGE_TOKEN_BUDGET
    assert _tokens(final) <= budget


def test_the_seat_keeps_a_verdict_joined_to_the_persons_request(window):
    """An old verdict followed by the person's next request (msg#5).  The
    ROLE-ORDER-GUARD joins the two and records the person's seat on the
    joined turn, so the wire protects it as the task turn, verdict and all
    (live 2026-11-21 12:46:45, "I am the child").  The seat's bound judges
    the joined turn too, and keeps both halves."""
    history = _request_history()
    assert _tokens(history) > PER_SLOT

    whole, final, seated, _budget = _both_paths(history)

    assert {'feed1', 5} <= _marks(whole), 'premise: the wire alone keeps both'
    assert {'feed1', 5} <= _marks(final), sorted(_marks(final), key=str)
    assert _marks(final) >= _marks(whole), sorted(_marks(whole) - _marks(final), key=str)


# ── 3. a bundled tool reply ─────────────────────────────────────────────

def test_a_bundled_reply_is_capped_and_counted_as_autogen_sends_it(window):
    """C3: two search results of about 12,000 tokens each, bundled in one
    role='tool' reply.  Its tool_responses are cut to one message's
    allowance (ContextFit.cap_texts) on an all-local turn too.  The seat
    counts what autogen sends, the capped responses, so the parent's 24,000
    tokens of content do not push the 30 turns before it out of a slot they
    fit in (live #104: 3,386,616 characters in one bundle)."""
    call, reply = _bundle(['call_a', 'call_b'], 6000)
    history = ([_task()] + _chat(1, 30, 120) + [call, reply]
               + [{'role': 'assistant', 'name': 'Assistant', 'content': _text(99, 20)}])

    kept = _run(_local_seat(), history)

    bundled = [m for m in kept if m.get('tool_responses')]
    assert len(bundled) == 1
    from core.token_utils import count_tokens_for_text
    assert sum(count_tokens_for_text(r['content'])
               for r in bundled[0]['tool_responses']) <= AUTOGEN_MESSAGE_TOKENS_PER_MESSAGE + 8
    assert _tags(kept) == _tags(history)


def test_a_bundled_reply_leaves_with_its_call(window):
    """The bound removes the oldest turns first, a tool call with its
    bundled reply as one: the reply answers by tool_responses ids, with no
    top-level tool_call_id.  A newer tool reply is the protected one.  The
    history is over the slot by less than the call alone, so a bound that
    split them would remove the call and keep the reply."""
    call, reply = _bundle(['call_d'], 40)
    newer_call, newer_reply = _bundle(['call_e'], 40)
    history = ([_task(), call, reply] + _chat(1, 60, 120) + [newer_call, newer_reply]
               + [{'role': 'assistant', 'name': 'Assistant', 'content': _text(99, 20)}])
    newest = history[-1]
    over = _tokens(history) - PER_SLOT
    newest['content'] += 'alpha ' * max(0, 20 - over)
    assert 0 < _tokens(history) - PER_SLOT < _tokens([call])

    kept = _run(_local_seat(), history)

    has_call = any(tc.get('id') == 'call_d' for m in kept for tc in m.get('tool_calls') or [])
    has_reply = any(r.get('tool_call_id') == 'call_d'
                    for m in kept for r in m.get('tool_responses') or [])
    assert has_call == has_reply, (has_call, has_reply)


# ── 4. hosted, mixed and the views are unchanged ────────────────────────

@pytest.fixture(scope='module')
def head_outputs():
    return json.loads(FIXTURE.read_text(encoding='utf-8'))


@pytest.mark.parametrize('kind', sorted(KINDS))
@pytest.mark.parametrize('case', sorted(_seat_cases()))
def test_hosted_mixed_and_view_seats_are_unchanged(window, head_outputs, case, kind):
    """A turn with any hosted model keeps today's window, its task turn
    widened to the served window's message room for [hosted, local] (C2).
    The speaker-selection views keep their fixed caps on any node."""
    limits, config_list, turn_window = KINDS[kind]
    seat = _seat(limits, config_list, turn_window)

    got = json.loads(json.dumps(_run(seat, _seat_cases()[case])))

    assert got == head_outputs[case][kind]


# ── 5. the wire drops the minimum, counting the body a bounded number of times

def test_the_wire_drops_the_minimum(window):
    """Owner 12-05: no slack.  The wire removes the oldest turns until the
    body fits, and not one more: putting back the newest turn it removed
    would not fit."""
    history = [_task()] + _chat(1, 200, 60) + [
        {'role': 'assistant', 'name': 'Assistant', 'content': _text(999, 60)}]

    final, budget = _wire(history)

    from core.token_utils import count_tokens_for_messages
    kept = _tags(final)
    removed = sorted(set(_tags(history)) - set(kept))
    assert removed == list(range(1, removed[-1] + 1)), 'not the oldest turns'
    assert count_tokens_for_messages(final) <= budget
    back = next(m for m in history if 'msg#%d ' % removed[-1] in m['content'])
    assert count_tokens_for_messages(final) + count_tokens_for_messages([back]) > budget


def test_the_wire_counts_the_body_a_bounded_number_of_times(window):
    """300 tool calls with their results, far over the budget.  The drop
    counted the whole remaining body after every unit it removed, so its
    work grew with the square of the history (1.2 s per call per 880,000
    characters, design_review probe D).  It now counts each message a
    bounded number of times."""
    import core.token_utils as tu
    history = [_task()]
    for i in range(300):
        history += [{'role': 'assistant', 'name': 'Assistant', 'content': None,
                     'tool_calls': [{'id': 'c%d' % i, 'type': 'function',
                                     'function': {'name': 'crawl', 'arguments': '{}'}}]},
                    {'role': 'tool', 'tool_call_id': 'c%d' % i,
                     'content': 'msg#%d page ' % (i + 1) + 'row ' * 40}]
    history.append({'role': 'assistant', 'name': 'Assistant', 'content': _text(999, 20)})
    counted = []
    real = tu.count_tokens_for_messages

    def counting(messages, model=None):
        counted.append(len(messages or []))
        return real(messages, model)
    window.setattr(tu, 'count_tokens_for_messages', counting)

    final, budget = _wire(history)

    n = len(history) + 1
    assert real(final) <= budget
    assert sum(counted) <= 10 * n, (sum(counted), n)


def test_the_wire_counts_the_body_a_bounded_number_of_times_when_it_cuts(window):
    """60 actions, each with its report turn, far over the budget.  The
    wire keeps the newest report turns (trim_to_budget's carriers), and
    whole they do not fit beside each other, so the drop cannot fit the
    body: the cut pass sizes each kept turn against all the others, and the
    room-given-back pass sizes them again.  Each counted the whole body to
    do it (rv_d6b2's p3_cost: 1,786 ms per call on what the seats hand on of
    a 526-message session).  The wire now keeps each message's count and
    recounts only the message it cuts."""
    import core.token_utils as tu
    from core.constants import WIRE_TRIM_MARKER
    history = _reported_actions()
    counted = []
    real = tu.count_tokens_for_messages

    def counting(messages, model=None):
        counted.append(len(messages or []))
        return real(messages, model)
    window.setattr(tu, 'count_tokens_for_messages', counting)

    final, budget = _wire(history)

    n = len(history) + 1
    cut = [m for m in final if WIRE_TRIM_MARKER in (m.get('content') or '')]
    assert len(cut) >= 10, 'premise: the cut pass cut %d turns' % len(cut)
    assert real(final) <= budget
    assert sum(counted) <= 10 * n, (sum(counted), n)


# ── 6. each text is encoded once ────────────────────────────────────────

class _Encodes:
    """The real encoding, noting every text it encodes.  A count inside a
    counted_once block is answered from the block's memo when the text was
    counted already, so the encodes, not the calls to count_tokens_for_text,
    are what a count costs."""

    def __init__(self, seen):
        import core.token_utils as tu
        self._enc = tu._get_encoding(None)
        self.name = self._enc.name
        self._seen = seen

    def encode(self, text, *args, **kwargs):
        self._seen.append(text)
        return self._enc.encode(text, *args, **kwargs)

    def decode(self, ids):
        return self._enc.decode(ids)


def _encodes(monkeypatch):
    """Every text core.token_utils encodes from here on, in order."""
    import core.token_utils as tu
    seen = []
    enc = _Encodes(seen)
    monkeypatch.setattr(tu, '_get_encoding', lambda model=None: enc)
    return seen


def test_the_seats_bound_counts_each_bundled_result_once(window):
    """T4's cap counts every result of a bundled reply (ContextFit.cap_texts),
    and the bound (fit_seat_history) counts what autogen sends of the reply,
    the same results.  Both run in one counted_once block, so each result is
    encoded once per call.  Both encoded them (rv_d6b2 p3_cost: 250,000
    characters encoded twice per call at 526 messages)."""
    history = [_task()]
    for i in range(40):
        call, reply = _bundle(['a%d' % i, 'b%d' % i], 150)
        history += [call, reply,
                    {'role': 'assistant', 'name': 'Assistant', 'content': _text(i + 1, 20)}]
    results = [r['content'] for m in history for r in m.get('tool_responses') or []]
    assert _tokens(history) > PER_SLOT, 'premise: the bound has to cut'
    seen = _encodes(window)

    kept = _run(_local_seat(), history)

    assert len(kept) < len(history), 'premise: the bound removed turns'
    times = [sum(1 for t in seen if t == r) for r in results]
    assert max(times) == 1, times


def test_the_wire_encodes_each_text_once_per_call(window):
    """Outside a turn the wire trim runs in a counted_once block of its own,
    so the texts it counts again within one call -- a cut turn's whole text
    sized for its room (chars_for_tokens), a tool result checked against the
    report after it, the same again in the run that reserves the pointer
    note -- are encoded once."""
    from core.constants import WIRE_TRIM_MARKER
    history = _reported_actions()
    seen = _encodes(window)

    final, budget = _wire(history)

    cut = [m for m in final if WIRE_TRIM_MARKER in (m.get('content') or '')]
    assert len(cut) >= 10, 'premise: the cut pass cut %d turns' % len(cut)
    repeated = {t[:60]: n for t, n in collections.Counter(seen).items() if n > 1}
    assert not repeated, repeated


def test_a_turn_encodes_each_text_once_across_its_calls(window):
    """recipe() and chat_agent() run under with_llm_context, and every call
    of their turn runs the seat chain and the wire on the turn's history
    again.  The turn carries its counts (core.token_utils.counted_once), so
    each text is encoded once per turn: the wire takes the seat's counts,
    and a call takes the calls before it.  They were encoded again on every
    call (rv_d6b2 p3_cost at 526 messages: chain 158 ms and wire 66 ms per
    call, most of it encoding).  Nothing is kept past the turn."""
    import core.token_utils as tu
    history = _reports_history()
    assert _tokens(history) > PER_SLOT, 'premise: the bound and the wire cut'
    seen = _encodes(window)
    finals = []

    @lol.with_llm_context('autogen.test')
    def turn(user_id, request_id):
        for upto in (len(history) - 4, len(history)):
            finals.append(_wire(_handled(_run(_local_seat(), history[:upto])))[0])

    turn('u1', 'r-turn')

    assert {'feed1', 30, 199} <= _marks(finals[-1]), 'premise: the wire kept them'
    repeated = {t[:60]: n for t, n in collections.Counter(seen).items() if n > 1}
    assert not repeated, repeated
    assert tu._counted_var.get() is None


def test_the_log_line_takes_autogens_count_of_a_text_once_per_turn(window):
    """Within a turn the token limiter's get_logs takes autogen's count of a
    text once, however many of the turn's calls log it.  The counts are
    autogen's own, kept under its name (count_once): a count
    core.token_utils took of the same text in the turn never answers for
    one, so the line stays autogen's."""
    from autogen.agentchat.contrib.capabilities import transforms
    import core.token_utils as tu
    util = transforms.transforms_util
    tokens = _local_seat()[1]
    texts = [_text(i, 40 + 7 * i) for i in range(6)]
    pre = [{'role': 'user' if i % 2 else 'assistant', 'content': t}
           for i, t in enumerate(texts)]
    post = pre[2:]
    want = transforms.MessageTokenLimiter.get_logs(tokens, pre, post)
    assert want[1], 'premise: a truncation line'
    calls = []
    real = util.count_text_tokens

    def counting(content):
        calls.append(content)
        return real(content)
    window.setattr(util, 'count_text_tokens', counting)

    @lol.with_llm_context('autogen.test')
    def turn(user_id, request_id):
        for t in texts:
            tu.count_tokens_for_text(t)   # ours first, in the same turn
        return [tokens.get_logs(pre, post) for _ in range(3)]

    assert turn('u1', 'r-logs') == [want] * 3
    assert sorted(calls) == sorted(texts), (len(calls), len(texts))


def test_the_token_limiters_log_line_is_autogens_counting_each_text_once(window):
    """The seat's token limiter answers TransformMessages' get_logs with
    autogen's own line and flag (MessageTokenLimiter.get_logs) and counts
    each text once: the messages it keeps hold the texts it was handed, and
    autogen counted both lists whole (83 ms of 303 per call at 526 messages,
    rv_d6b2 p3_cost)."""
    from autogen.agentchat.contrib.capabilities import transforms
    util = transforms.transforms_util
    tokens = _local_seat()[1]
    a, b = _text(1, 50), _text(2, 70)
    parts = [{'type': 'text', 'text': _text(3, 30)},
             {'type': 'image_url', 'image_url': {'url': 'https://x.io/i.png'}}]
    pre = [{'role': 'user', 'name': 'User', 'content': a},
           {'role': 'assistant', 'name': 'Assistant', 'content': b},
           {'role': 'user', 'name': 'User', 'content': parts},
           {'role': 'assistant', 'content': None, 'tool_calls': []},
           {'role': 'tool', 'tool_call_id': 'c1'},
           {'role': 'user', 'name': 'StatusVerifier', 'content': a}]
    cases = [(pre, pre[1:]), (pre, list(pre)), (pre, []), ([], []),
             (pre, [dict(pre[0], content=a[:40])] + pre[2:])]
    calls, depth = [], [0]
    real = util.count_text_tokens

    def counting(content):
        # The calls get_logs makes; count_text_tokens calls itself for each
        # part of a multimodal content.
        if not depth[0]:
            calls.append(content)
        depth[0] += 1
        try:
            return real(content)
        finally:
            depth[0] -= 1
    for before, after in cases:
        want = transforms.MessageTokenLimiter.get_logs(tokens, before, after)
        window.setattr(util, 'count_text_tokens', counting)
        del calls[:]
        got = tokens.get_logs(before, after)
        window.setattr(util, 'count_text_tokens', real)
        assert got == want
        texts = {m['content'] if isinstance(m['content'], str) else id(m['content'])
                 for m in before + after if 'content' in m}
        assert len(calls) == len(texts), (len(calls), len(texts))
