"""A step that never calls the one tool it names is made to call it after
its first round, not after three rounds of the same nudge.

MEASURED live 18 Dec 2026 on the installed build (request
walk1218_1797562722186, agent 361, 08:28:43 to 08:29:47 IST; review
D:/HART/lanes/reviews/hevolve-66e6/rv_wrongtool1218_design.md).  Step 1 was
"get_data_by_key: child_name".  The local model called ask_person instead, 15
times with one argument string; the 12 calls that ran were each refused
`unknown_purpose`.  The round loop posted the same autonomy nudge three times.
The forced tool call (#444) arms only when a 'completed' verdict is checked,
so it first fired at call 19.  Step 1 took 19 model calls and about 38 s for
one memory read.

The reviewed change (R1 to R3 of that review): a nudge round of a step that
owes ONE tool it never called is a re-steer.  The round loop writes the
gate's own refusal record through the gate's writer, and posts through the
advance door's poster, which binds the Helper's next model call to the tool.
It fires only where #444 itself forces (reuse_recipe._reuse_tool_to_force);
everywhere else the nudge is posted as before.  It spends the one re-steer
budget and never gives a step up.

These tests drive the REAL turn (rr.chat_agent and its round loop) on the
real group of test_a_steered_helper_is_made_to_call_the_tool_it_owes.py: the
real fabrication gate, autogen's real client and the real wire hook.  The
fakes are that file's two HTTP boundaries (the model server and the person's
message endpoint).  The refusal is the real ask_person tool's own: the wrong
call is run by the real executor, as live.  The turn is driven as
test_the_agent_may_stay_silent_on_speech_not_for_it.py drives it.

On the parent 80bbed28e (no product change), measured before the change
(4 failed, 7 passed):
    RED    the two tests of the case, the mid-flow send step and the budget
           test that needs a forced call (each for the reason in its docstring)
    GUARD  the other seven (they pin "unchanged")

    python -m pytest tests/unit/test_a_step_that_ignores_its_named_tool_is_made_to_call_it.py -q
"""
from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

pytest.importorskip('autogen', reason='autogen not installed')
pytest.importorskip('httpx')

from tests.unit.test_create_loop_end_to_end import (  # noqa: E402,F401  (fixture)
    PROMPT_ID, USER_ID, create_env)
from tests.unit.test_a_steered_helper_is_made_to_call_the_tool_it_owes import (  # noqa: E402,F401
    FORCED_LOOKUP, HOSTED_ENTRY, LOCAL_ENTRY, LOOKUP, LOOKUP_CALL, RID, SEND,
    SEND_TEXT, STEP_LOOKUP, STEP_OR, STEP_PROSE, STEP_SEND, _client_code,
    _send_call, every_list, forced, h, last_text, results_of)
from tests.unit.test_reuse_reply_is_evidence import (  # noqa: E402,F401  (fixture)
    ASK_LINE, speech)

ASK = 'ask_person'
#: The live wrong call: a file request whose purpose is the step's own words.
#: The real tool refuses it `unknown_purpose` (person_ask._refusal).
WRONG_CALL = (ASK, {'component': json.dumps({
    'type': 'file_request', 'purpose': STEP_LOOKUP,
    'description': 'A file this step reads.'})})
REFUSED = 'unknown_purpose'
STEP_TWO_TOOLS = ('get_data_by_key: child_name, then send_message_to_user: '
                  'tell the person the saved value')
HELPER_WORDS = '@Assistant please carry on with this step.'
STEP_DONE = 'The key child_name holds no saved value yet.'
NEXT_DONE = 'Wear a light cotton shirt today.'
FINAL = 'Nothing is saved under that key yet. Wear a light cotton shirt today.'
WRITTEN = ('It is 31 degrees and humid in Chennai today. Rain is likely after '
           '4 pm, so an umbrella is worth carrying.')
STEER_1 = 'Action 1 is NOT complete'


@pytest.fixture
def loop(h, monkeypatch):
    """The real REUSE turn (rr.chat_agent) on the shared real group, on the
    model config the group was built on, as a person's own turn."""
    rr = h.rr
    from hartos.threadlocal import thread_local_data as tld
    monkeypatch.setattr(rr, 'get_role', lambda *a, **k: 'Planner')
    ups = []

    def build(step=STEP_LOOKUP, config=(LOCAL_ENTRY,), **kw):
        s = h.build(step_text=step, config=config, **kw)
        s.config = config
        rr.user_journey[s.up] = 'UseBot'
        rr.llm_call_track[s.up] = {'count': 0, 'original_prompt': False}
        ups.append(s.up)
        return s

    def say(s, words='please carry on', request_id=RID):
        mark, gmark = len(h.wire.sent), len(s.group.messages)
        before = tld.get_request_id()
        tld.set_request_id(request_id)
        # The turn's model is the one the group was built on: a turn with no
        # override would be re-bound to the module's own config list
        # (helper.group_turn), and the hosted case would stop being hosted.
        tld.set_model_config_override([dict(e) for e in s.config])
        try:
            with h.env.app.app_context():
                reply = rr.chat_agent(USER_ID, words, PROMPT_ID, None, request_id)
        finally:
            tld.clear_model_config_override()
            tld.set_request_id(before or '')
        return SimpleNamespace(reply=reply, sent=h.wire.sent[mark:],
                               messages=list(s.group.messages[gmark:]))
    yield SimpleNamespace(h=h, rr=rr, build=build, say=say)
    for store in ('user_journey', 'llm_call_track'):
        cache = getattr(rr, store, None)
        for up in ups:
            if cache is not None and hasattr(cache, 'pop'):
                cache.pop(up, None)


# --- the scripted seats ----------------------------------------------------------

def _script(loop, s, wrong=WRONG_CALL, ends_on=LOOKUP, helper=None, verdict=None):
    """A model that does the wrong thing at step 1 until ``ends_on`` has been
    called (never, when None): ``wrong`` is its every answer, a (name, args)
    call or a text.  The Helper calls the lookup only when its call is
    forced (what #444 measured); free, it writes a line.  The verifier says
    'pending' for step 1 until then, so no verdict arms #444 by the gate."""
    h, rr = loop.h, loop.rr

    def done():
        return bool(ends_on) and bool(h.wire.call_ids.get(ends_on))

    def assistant(body, n):
        if rr._REUSE_SYNTHESIS_ANSWER_SHAPE in last_text(body):
            return {'content': json.dumps({'message2userfinal': FINAL})}
        if rr.user_tasks[s.up].current_action != 1:
            return {'content': NEXT_DONE}
        if done():
            return {'content': STEP_DONE}
        if isinstance(wrong, str):
            return {'content': wrong}
        return {'content': None, 'calls': [wrong]}

    def free_or_forced(body, n):
        if forced(body) == LOOKUP:
            return {'content': None, 'calls': [LOOKUP_CALL]}
        return {'content': HELPER_WORDS}

    def verifier(body, n):
        aid = rr.user_tasks[s.up].current_action
        status = 'completed' if (aid != 1 or done()) else 'pending'
        return {'content': json.dumps({
            'status': status, 'action_id': aid, 'message': 'checked the step',
            'can_perform_without_user_input': 'yes'})}

    h.wire.answers.update({'Assistant': assistant,
                           'Helper': helper or free_or_forced,
                           'StatusVerifier': verdict or verifier})


def _contents(messages):
    return [str(m.get('content') or '') for m in messages if isinstance(m, dict)]


def _nudges(loop, messages):
    return [c for c in _contents(messages) if c == loop.rr._REUSE_AUTONOMY_NUDGE]


def _steers(messages):
    return [c for c in _contents(messages) if c.startswith(STEER_1)]


def _forced_bodies(r):
    return [(x.seat, forced(x.body)) for x in r.sent if 'tool_choice' in x.body]


def _budget(loop, s):
    return (loop.rr._reuse_resteer_counts.get((s.up, 1), 0),
            (s.up, 1) in loop.rr._reuse_fab_pending)


def _summary(loop, s, r):
    return (f'model calls={len(r.sent)} seats={[x.seat[0] for x in r.sent]} '
            f'nudges={len(_nudges(loop, r.messages))} steers={len(_steers(r.messages))} '
            f'forced={_forced_bodies(r)} wrong_calls={len(loop.h.wire.call_ids.get(ASK) or [])} '
            f'lookups={len(loop.h.wire.call_ids.get(LOOKUP) or [])} '
            f'action={loop.rr.user_tasks[s.up].current_action} budget={_budget(loop, s)} '
            f'reply={str(r.reply)[:60]!r}')


def _nudged_every_round_and_nothing_forced(loop, s, r):
    """What "unchanged" is for a step the change must leave alone: the nudge
    is the only thing the round loop posts for step 1, round after round
    for at least the step's own allowance (a step that names no tool earns
    more rounds from any tool result, up to the turn's); no model call
    carries tool_choice; and step 1 does not move."""
    rr = loop.rr
    print(_summary(loop, s, r))
    assert _forced_bodies(r) == [], f'a model call was forced: {_summary(loop, s, r)}'
    assert _steers(r.messages) == [], (
        f'the round loop re-steered step 1: {_steers(r.messages)[:1]}')
    assert len(_nudges(loop, r.messages)) >= rr._REUSE_ROUNDS_PER_ACTION, (
        f'the nudge was not posted every round: {_summary(loop, s, r)}')
    assert rr.user_tasks[s.up].current_action == 1, 'step 1 moved'


# --- the case ------------------------------------------------------------------------

def test_the_first_helper_call_after_the_seed_round_names_the_steps_tool(loop):
    """THE CASE.  Step 1 names get_data_by_key.  The Assistant calls
    ask_person instead, every time, and each call is refused
    `unknown_purpose` by the real tool.  No verdict says 'completed'.  The
    first thing the round loop posts after the seed round is the gate's
    re-steer naming the tool, not the nudge, and the Helper's next model
    call carries tool_choice naming get_data_by_key.

    RED at 80bbed28e: the round loop posts the autonomy nudge (12 times,
    66 model calls, all the Assistant's) and the Helper is never called."""
    h, rr = loop.h, loop.rr
    s = loop.build()
    _script(loop, s)
    r = loop.say(s)
    print(_summary(loop, s, r))
    refused = results_of(every_list(s), ASK)
    assert refused and all(REFUSED in x for x in refused), (
        f'precondition: the wrong call is not refused {REFUSED}: {refused[:1]!r}')
    posted = [c for c in _contents(r.messages)
              if c == rr._REUSE_AUTONOMY_NUDGE or c.startswith(STEER_1)]
    assert posted, f'precondition: the round loop posted nothing: {_summary(loop, s, r)}'
    assert posted[0].startswith(STEER_1) and LOOKUP in posted[0], (
        'after the seed round the round loop posted the nudge, not the '
        f're-steer naming {LOOKUP}: {posted[0][:80]!r}')
    helper_calls = h.wire.of('Helper', r.sent)
    assert helper_calls, 'the re-steer never reached the Helper'
    assert helper_calls[0].body.get('tool_choice') == FORCED_LOOKUP, (
        'the Helper\'s first call after the seed round is not made to call the '
        f"tool the step names: tool_choice={helper_calls[0].body.get('tool_choice')!r}")
    assert all('tool_choice' not in x.body for x in helper_calls[1:]), (
        f'a later Helper call is forced too: {_forced_bodies(r)}')


def test_the_named_tool_runs_once_and_the_step_ends_without_a_nudge(loop):
    """THE CASE, its outcome.  The forced lookup runs once, the verifier then
    says 'completed', step 1 advances, and step 1 was never nudged.  The
    wrong tool is called in the seed round only.

    RED at 80bbed28e: the lookup never runs (0 results) and step 1 is
    still current after 12 nudges."""
    h, rr = loop.h, loop.rr
    s = loop.build()
    _script(loop, s)
    r = loop.say(s)
    print(_summary(loop, s, r))
    ran = results_of([r.messages], LOOKUP)
    assert len(ran) == 1, f'the lookup ran {len(ran)} time(s), not once: {_summary(loop, s, r)}'
    assert len(h.wire.call_ids.get(LOOKUP) or []) == 1, 'the lookup was called again'
    assert rr.user_tasks[s.up].current_action > 1, 'step 1 did not advance'
    contents = _contents(r.messages)
    step_2 = next((i for i, c in enumerate(contents) if 'Action #2' in c), len(contents))
    assert rr._REUSE_AUTONOMY_NUDGE not in contents[:step_2], (
        f'step 1 was nudged: {_summary(loop, s, r)}')
    # One re-steer names the tool.  (The gate may still ask this scripted
    # Assistant, which wrote no line before the lookup ran, for the step's
    # sentence: its own rule for a read step, as before the change.)
    named = [c for c in _steers(r.messages) if LOOKUP in c]
    assert len(named) == 1, f'step 1 was re-steered to the lookup {len(named)} times'


# --- guards: the nudge stays where #444 would not force ------------------------------------

def test_a_step_that_names_no_tool_is_nudged_every_round(loop):
    """A step whose words name no tool, whose Assistant calls the refused
    tool every time: the gate owes no tool, so the nudge is posted every
    round and nothing is forced.

    GUARD at 80bbed28e: passes on the unchanged code."""
    s = loop.build(STEP_PROSE)
    _script(loop, s, ends_on=None)
    r = loop.say(s)
    _nudged_every_round_and_nothing_forced(loop, s, r)
    assert _budget(loop, s) == (0, False), _budget(loop, s)


def test_a_named_tool_that_ran_and_failed_is_not_forced(loop):
    """The T7a shape.  Step 1 names the send; the Assistant calls it every
    time without expects_reply and the executor answers "Error: ...".  The
    tool WAS called, so the model stays free to report the failure: the
    nudge every round, no tool_choice, and no re-steer spent.

    GUARD at 80bbed28e: passes on the unchanged code."""
    h = loop.h
    s = loop.build(STEP_SEND)
    _script(loop, s, wrong=(SEND, {'text': SEND_TEXT}), ends_on=None)
    r = loop.say(s)
    failed = results_of(every_list(s), SEND)
    assert failed and all(x.lstrip().startswith('Error') for x in failed), (
        f'precondition: the send did not fail: {failed[:1]!r}')
    assert h.person == [], 'precondition: nothing reached the person'
    _nudged_every_round_and_nothing_forced(loop, s, r)
    assert _budget(loop, s) == (0, False), _budget(loop, s)


def test_a_hosted_helper_is_not_forced(loop):
    """The T7d shape.  The case itself, but the Helper's model is hosted:
    how a hosted model answers a forced choice is not measured, so it is not
    forced.  The nudge every round, and the words-only re-steer does not
    replace it or spend the budget.

    GUARD at 80bbed28e: passes on the unchanged code."""
    h = loop.h
    s = loop.build(config=(HOSTED_ENTRY,))
    _script(loop, s)
    r = loop.say(s)
    assert r.sent and all(x.host == 'api.openai.com' for x in r.sent), (
        f'precondition: the hosted entry did not answer: {sorted({x.host for x in r.sent})}')
    assert h.fabricated(s) == [LOOKUP], 'precondition: the gate owes the lookup'
    _nudged_every_round_and_nothing_forced(loop, s, r)
    assert _budget(loop, s) == (0, False), _budget(loop, s)


def test_a_step_that_owes_two_tools_is_not_forced(loop):
    """Step 1 names the lookup AND the send and neither ran: no single tool
    is owed, so nothing is forced and the nudge is posted every round.

    GUARD at 80bbed28e: passes on the unchanged code."""
    h = loop.h
    s = loop.build(STEP_TWO_TOOLS)
    _script(loop, s, ends_on=None)
    r = loop.say(s)
    assert sorted(h.fabricated(s)) == sorted([LOOKUP, SEND]), (
        f'precondition: the gate does not owe both tools: {h.fabricated(s)}')
    _nudged_every_round_and_nothing_forced(loop, s, r)
    assert _budget(loop, s) == (0, False), _budget(loop, s)


def test_a_step_that_names_a_choice_of_tools_is_not_forced(loop):
    """Step 1 names txt2img OR the send and neither ran: either will do, so
    no one tool is named.  The nudge every round, nothing forced.

    GUARD at 80bbed28e: passes on the unchanged code."""
    h = loop.h
    s = loop.build(STEP_OR)
    _script(loop, s, ends_on=None)
    r = loop.say(s)
    assert len(h.fabricated(s)) == 2, (
        f'precondition: the gate does not owe a choice of two: {h.fabricated(s)}')
    _nudged_every_round_and_nothing_forced(loop, s, r)
    assert _budget(loop, s) == (0, False), _budget(loop, s)


def test_the_last_send_only_step_that_wrote_its_answer_is_not_forced(loop):
    """The #436 step.  A one-step flow whose step names only the send; the
    Assistant writes its answer instead of sending it, on a person's own
    turn, and no verdict says 'completed'.  The verdict path lets that
    written answer stand as the turn's reply; the round loop must not force
    a send of it.  No tool_choice, nothing sent to the person.

    GUARD at 80bbed28e: passes on the unchanged code."""
    h, rr = loop.h, loop.rr
    s = loop.build(STEP_SEND, next_step=None)
    assert len(rr.user_tasks[s.up].actions) == 1, 'precondition: a one-step flow'
    _script(loop, s, wrong=WRITTEN, ends_on=None)
    r = loop.say(s)
    print(_summary(loop, s, r))
    assert h.fabricated(s) == [SEND], 'precondition: the gate owes the send'
    assert _forced_bodies(r) == [], f'a model call was forced: {_summary(loop, s, r)}'
    assert h.person == [], f'{len(h.person)} message(s) were sent to the person'
    assert _steers(r.messages) == [], 'the round loop re-steered the written answer'
    assert _budget(loop, s) == (0, False), _budget(loop, s)


def test_the_same_send_step_in_the_middle_of_a_flow_is_forced(loop):
    """The other side of the #436 bound: the same step and the same written
    answer, but another step follows it.  A line written mid-flow is not the
    turn's answer, so the step is made to call the send it names.

    RED at 80bbed28e: no model call carries tool_choice (12 nudges) and
    nothing reaches the person."""
    h = loop.h
    s = loop.build(STEP_SEND)
    _script(loop, s, wrong=WRITTEN, ends_on=SEND,
            helper=lambda body, n: ({'content': None, 'calls': [_send_call()]}
                                    if forced(body) == SEND else {'content': HELPER_WORDS}))
    r = loop.say(s)
    print(_summary(loop, s, r))
    assert (('Helper', SEND) in _forced_bodies(r)), (
        f'the Helper was not made to call the send: {_summary(loop, s, r)}')
    assert [p.get('message') for p in h.person] == [SEND_TEXT], (
        f'{len(h.person)} message(s) reached the person, not the one send')


# --- the reply turn of a rebuilt session ------------------------------------------------

def test_a_reply_to_an_ask_the_rebuilt_session_no_longer_holds_forces_no_send(
        speech, monkeypatch):  # noqa: F811
    """The first reply after a restart (rv_99b1, the reviewer's open check).
    Step 1 only asks the person, and its question went out on the turn
    before.  The session's agents then leave the cache: the group is rebuilt
    with an empty log, so the ask's send is in no list the gate reads, and
    the ledger still holds the open ask.  The person's reply arrives and the
    verifier says 'pending' after the reply's seed round, so the round loop
    reaches its nudge site with a local Helper that holds the send.

    The gate lets the person's reply stand in for the send
    (reuse_recipe._reuse_reply_receipt).  The nudge site must read the same
    rule: no refusal recorded from the round loop, no send forced, and the
    person is not asked the question they just answered."""
    import sys
    from hartos import reuse_recipe

    def pending_for_the_replys_seed_round(state, aid, content):
        """'pending' on the reply turn until the round loop has posted its
        nudge or a re-steer for step 1: the whole seed round, no longer."""
        posted = any(s == reuse_recipe._REUSE_AUTONOMY_NUDGE or s.startswith(STEER_1)
                     for s in state['steers'])
        if aid == 1 and state['turn'] == 'reply' and not posted:
            state['reply_pending_said'] = True
            return json.dumps({'status': 'pending', 'action_id': 1,
                               'message': 'checking the attempt'})
        return None

    run = speech(ask_verdict='pending', verdict_script=pending_for_the_replys_seed_round)
    rr = run.rr
    assert run.turn('hi, I am ready', 'request-1') == ASK_LINE
    assert run.state['sends'] == [ASK_LINE] and rr.user_tasks[run.key].current_action == 1

    # The restart: the rebuilt group starts with an empty log, on a Helper
    # whose one model entry is the node's own server and whose schema holds
    # the send (what #444 needs to force it).
    agents = rr.user_agents[run.key]
    helper = agents[4]
    helper.llm_config = {
        'config_list': [dict(LOCAL_ENTRY)],
        'tools': [{'type': 'function', 'function': {'name': SEND}}]}
    for seat in list(run.gc.agents) + [agents[3]]:
        seat.clear_history()
    run.gc.messages.clear()

    recorded, would_force, owed_at_site = [], [], []
    record, to_force, outstanding = (rr._reuse_record_tool_refusal,
                                     rr._reuse_tool_to_force,
                                     rr._reuse_outstanding_tools)

    def spy_record(user_prompt, action_id, tools):
        recorded.append((sys._getframe(1).f_code.co_name, action_id, list(tools)))
        return record(user_prompt, action_id, tools)

    def spy_to_force(user_prompt, action_id):
        found = to_force(user_prompt, action_id)
        if found is not None:
            would_force.append((sys._getframe(1).f_code.co_name, found[1]))
        return found

    def spy_outstanding(user_prompt, action_id, group_chat):
        owed = outstanding(user_prompt, action_id, group_chat)
        if sys._getframe(1).f_code.co_name == 'get_agent_response':
            owed_at_site.append((action_id, list(owed)))
        return owed

    monkeypatch.setattr(rr, '_reuse_record_tool_refusal', spy_record)
    monkeypatch.setattr(rr, '_reuse_tool_to_force', spy_to_force)
    monkeypatch.setattr(rr, '_reuse_outstanding_tools', spy_outstanding)

    mark = len(run.state['steers'])
    reply = run.cold_turn('ba', 'request-2', kind='reply')
    steers = run.state['steers'][mark:]
    print(f'owed at the nudge site={owed_at_site} recorded={recorded} '
          f'would_force={would_force} sends={run.state["sends"]} '
          f'action={rr.user_tasks[run.key].current_action} reply={str(reply)[:60]!r}')

    assert run.state.get('reply_pending_said'), (
        "precondition: the verifier never said 'pending' on the reply turn")
    assert (1, [SEND]) in owed_at_site, (
        'precondition: the round loop did not reach step 1 with the send read '
        f'as outstanding on the rebuilt session: {owed_at_site}')
    from_the_loop = [r for r in recorded if r[0] == 'get_agent_response']
    assert from_the_loop == [], (
        'the round loop recorded a refusal for an ask-only step whose person '
        f'had just answered: {from_the_loop}')
    assert would_force == [], f'a send was about to be forced: {would_force}'
    assert getattr(helper, '_hart_forced_tool', None) is None
    assert not any(s.startswith(STEER_1) for s in steers), (
        f'step 1 was re-steered to send again: {[s[:80] for s in steers if s.startswith(STEER_1)]}')
    assert run.state['sends'] == [ASK_LINE], 'the person was asked again'


# --- the budget ---------------------------------------------------------------------------

def test_a_step_whose_resteers_are_spent_is_nudged_and_not_given_up(loop):
    """The case, with the step's re-steers already spent this turn (set at
    the first check between rounds, after the turn's refill).  The round
    loop posts the nudge every round, forces nothing, and the step is not
    recorded GAVE_UP: giving up is decided only when a verdict is checked.

    GUARD at 80bbed28e: passes on the unchanged code."""
    from hartos.lifecycle_hooks import ActionState, get_action_state
    h, rr = loop.h, loop.rr
    s = loop.build()
    _script(loop, s)

    def spend(messages):
        rr._reuse_resteer_counts[(s.up, 1)] = rr._REUSE_FAB_STEER_MAX
        return False
    h.between.hook = spend
    r = loop.say(s)
    h.between.hook = None
    _nudged_every_round_and_nothing_forced(loop, s, r)
    assert get_action_state(s.up, 1) != ActionState.GAVE_UP, 'step 1 was given up'
    assert _budget(loop, s) == (rr._REUSE_FAB_STEER_MAX, False), _budget(loop, s)


def test_forced_calls_that_run_nothing_spend_the_budget_then_the_nudge_returns(loop):
    """The case, with a Helper that answers every forced call in words (no
    call).  Each such round spends one of the step's re-steers
    (reuse_recipe._reuse_resteer_counts, the gate's one budget); once they
    are spent the round loop posts the nudge again, and the step is never
    recorded GAVE_UP by the round loop.

    RED at 80bbed28e: no call is ever forced (12 nudges), so no re-steer
    is spent."""
    from hartos.lifecycle_hooks import ActionState, get_action_state
    h, rr = loop.h, loop.rr
    s = loop.build()
    _script(loop, s, helper=lambda body, n: {'content': HELPER_WORDS})
    r = loop.say(s)
    print(_summary(loop, s, r))
    assert _forced_bodies(r) == [('Helper', LOOKUP)] * rr._REUSE_FAB_STEER_MAX, (
        f'the Helper was not forced once per re-steer of the budget: {_summary(loop, s, r)}')
    contents = _contents(r.messages)
    last_steer = max(i for i, c in enumerate(contents) if c.startswith(STEER_1))
    assert rr._REUSE_AUTONOMY_NUDGE in contents[last_steer + 1:], (
        'with the budget spent the nudge was not posted')
    assert rr._REUSE_AUTONOMY_NUDGE not in contents[:last_steer], (
        'the nudge was posted while the step still had re-steers')
    assert get_action_state(s.up, 1) != ActionState.GAVE_UP, 'step 1 was given up'
    assert rr.user_tasks[s.up].current_action == 1, 'step 1 moved'
    assert _budget(loop, s) == (rr._REUSE_FAB_STEER_MAX, False), _budget(loop, s)
