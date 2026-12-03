"""A tool the step names only for a condition that does not hold is not
demanded once the verifier says so and a read this turn shows it (#322 A1).

STATUS 2026-12-03: option A below was DROPPED after its held-out A/B failed on
the local 4B (hevolve-66e6, 66e67cad/a1_ab): the prompt half did not fire on
held-out cases and excused a made-up name once.  #322 A1 stays an open defect.
The tests marked _A1_DROPPED pin option A's shape and fail at HEAD (strict
xfail: one that starts passing fails the run, so its marker goes with the fix);
the unmarked ones guard today's refusal and pass.  Any later A1 must need a
read for EVERY key its condition names: in the A/B the 4B wrote a correctly
keyed not_run after reading only child_name, which "a non-empty read this
turn" would have accepted.

WHAT WENT WRONG (live 2026-12-03, speech agent 95568353503, turn
msg_1796262763851_0c92sg, live_1203/logs/server_071029_to_end.log).  Action 4
reads "send_message_to_user: If child_name, home_language, or known_words are
missing, ask the parent for them ...".  Actions 1-3 had read all three
(Zoey, Tamil, the four words), so there was nothing to ask:

    07:24:45,515  verdict completed: "User already has all information
                  (child_name: Zoey ...). No new data needed from user."
    07:24:45,539  [FAB-GUARD] action 4 names tool(s) ['send_message_to_user'];
                  executed=['ask_person']; unrun=['send_message_to_user']
    07:24:45,542  [FABRICATED-COMPLETE] refusing to advance action 4 ...
                  (attempt 1/3)

and the re-steer ("@Helper call send_message_to_user now with real
arguments") made the agent greet the child early ("Hello Zoey! ... Can you
hear my voice?", 07:24:57).  Action 10 ("If not, re-engage ...") did the same
at 07:39:43 after the child had answered.

THE RULE (hartos-84's review and its option (A), binding):
  * The StatusVerifier's verdict may name tools the step names that should
    not run this time, each with its reason in its own words, under one key
    (core.constants.VERDICT_NOT_RUN_KEY, read by REUSE's verifier prompt and
    by the readers alike).  Only the CURRENT verdict counts, by window
    position: the newest verdict after this action's latest dispatch, never
    by the verdict's own action_id (25 of 65 verdicts for action 4 carried
    24, _reuse_latest_verdict's docstring).
  * The verdict alone is never the proof.  The pipeline finds it, as it finds
    every receipt: a READ result (get_data_by_key, get_saved_metadata) from
    this turn's seed onward, non-empty, not failed, not the not-found answer.
    With one, the fabrication gate does not demand the tool, logs
    "[FAB-GUARD] not_run by verdict: <tool>: <why>" and never counts it as
    run; without one, the tool is demanded exactly as before.
  * When every tool the step names is excused, the receipt is that read,
    kind not_run, and the step's recorded result is "not run: <tool>:
    <why>".  The commit gate admits a bookkeeping read ONLY for that kind,
    and only from this turn; the StatusVerifier JSON alone is still never a
    receipt.  A step where another named tool ran completes on that tool's
    receipt, as before.
  * Every other unrun tool is refused exactly as before, the re-steer for
    tools still owed is unchanged, and a not_run naming a tool the step does
    not name is ignored.

Real code: REUSE's _advance_reuse_action with its real gate, readers and
receipt pick, and lifecycle_hooks' real commit gate; the ledger, the state
writers and the learning promotion are recorded, not run.

    python -m pytest tests/unit/test_a_tool_the_verdict_says_not_to_run_is_not_demanded.py -q --noconftest
"""
import json
import logging
from types import SimpleNamespace

import pytest

import hartos.lifecycle_hooks as lh
import integrations.service_tools.registry as reg_mod
from integrations.service_tools.registry import ServiceToolRegistry

_A1_DROPPED = pytest.mark.xfail(strict=True, reason=(
    "#322 A1 dropped 12-03 after failed held-out A/B (66e67cad/a1_ab); pins option "
    "A's shape; a later A1 fix of another shape rewrites these"))

SESSION = '10202_95568353503'
TOOLS = ['get_data_by_key', 'save_data_in_memory', 'send_message_to_user']
SEND = 'send_message_to_user'
NOT_FOUND = ("Key not found in stored data. Nothing is saved at child_name. "
             "If nothing was saved yet, this is a first visit: carry on without it.")

# The live flow's first five steps, verbatim (the 12-03 dispatches).
STEP1 = 'get_data_by_key: child_name'
STEP2 = 'get_data_by_key: home_language'
STEP3 = 'get_data_by_key: known_words'
STEP4 = ('send_message_to_user: If child_name, home_language, or known_words are '
         'missing, ask the parent for them in English and save each as child_name, '
         'home_language, and known_words respectively. If the child or parent '
         'requests a different language, update home_language and use it from '
         'now on.')
STEP5 = ('send_message_to_user: Send a chat message in home_language greeting the '
         'child by name once.')
# What the live recipe banked for steps 4 and 5 (the dispatch's "follow these
# steps"): a read and the send.
BANKED = [{'steps': 'get_data_by_key(key)', 'tool_name': 'get_data_by_key'},
          {'steps': 'send_message_to_user(text, expects_reply)',
           'tool_name': 'send_message_to_user'}]
WHY = 'all three details are present'
WORDS = "['அம்மா', 'அப்பா', 'பந்து', 'தண்ணீர்']"


class _Agent:
    def __init__(self, name):
        self.name = name
        self._function_map = {t: (lambda **kw: None) for t in TOOLS}
        self.llm_config = {'tools': [{'function': {'name': t}} for t in TOOLS]}
        self._oai_messages = {}


class _Chat:
    def __init__(self, messages):
        self.messages = list(messages)
        self.agents = [_Agent('Helper'), _Agent('Assistant')]


class _Task:
    def __init__(self, actions, current, seen):
        self.actions = list(actions)
        self.current_action = current
        self.evidence_seen_call_ids = set(seen)

    def get_action(self, idx):
        return self.actions[idx]


def _call(cid, tool, args):
    return {'role': 'assistant', 'name': 'Assistant', 'content': None,
            'tool_calls': [{'id': cid, 'type': 'function', 'function': {
                'name': tool, 'arguments': json.dumps(args)}}]}


def _result(cid, body):
    return {'role': 'tool', 'name': 'Assistant', 'content': body,
            'tool_responses': [{'tool_call_id': cid, 'role': 'tool', 'content': body}]}


def _dispatch(aid, step):
    return {'role': 'user', 'name': 'ChatInstructor',
            'content': f'Perform this action -> Action #{aid}:{step}\n follow these steps: []'}


def _seed(aid, step, words='Hello. Can we play now?'):
    """The turn's first message, as _reuse_seed_message posts it: the
    dispatch, then the person's words."""
    return {'role': 'user', 'name': 'User',
            'content': f'Perform this action -> Action #{aid}:{step}\n\n{words}\n follow these steps: []'}


def _verdict(aid, not_run=None, status='completed', message='done'):
    body = {'status': status, 'action': 'current action', 'action_id': aid,
            'message': message}
    if not_run is not None:
        body['not_run'] = not_run
    return {'role': 'user', 'name': 'StatusVerifier', 'content': json.dumps(body)}


def _reads(values=('Zoey', 'Tamil', WORDS), seed=True):
    """Actions 1-3 of the live turn: each read and its verdict.  The first
    dispatch is the turn's seed (the person's words ride on it)."""
    out = []
    for aid, step, cid, key, value in zip(
            (1, 2, 3), (STEP1, STEP2, STEP3), ('r1', 'r2', 'r3'),
            ('child_name', 'home_language', 'known_words'), values):
        order = _seed(aid, step) if (aid == 1 and seed) else _dispatch(aid, step)
        out += [order, _call(cid, 'get_data_by_key', {'key': key}),
                _result(cid, value), _verdict(aid, message=f'{key}: {value}')]
    return out


SEEN = {'r1', 'r2', 'r3'}     # on the wire when action 4 was dispatched


def _actions(step4=STEP4):
    return [{'action': STEP1, 'recipe': [BANKED[0]], 'can_perform_without_user_input': 'yes'},
            {'action': STEP2, 'recipe': [BANKED[0]], 'can_perform_without_user_input': 'yes'},
            {'action': STEP3, 'recipe': [BANKED[0]], 'can_perform_without_user_input': 'yes'},
            {'action': step4, 'recipe': list(BANKED), 'can_perform_without_user_input': 'yes'},
            {'action': STEP5, 'recipe': list(BANKED), 'can_perform_without_user_input': 'yes'}]


@pytest.fixture
def session(monkeypatch):
    """The live session on ``messages``, current action ``aid``; the turn
    starts at the message ``seed`` (default: the first)."""
    flask = pytest.importorskip('flask')
    import hartos.reuse_recipe as rr
    reg = ServiceToolRegistry.__new__(ServiceToolRegistry)
    reg._tools = {}
    monkeypatch.setattr(reg_mod, 'service_tool_registry', reg)
    app = flask.Flask('not_run_walk')

    def _open(messages, aid, seen=SEEN, request_id='msg_1796262763851_0c92sg',
              seed=0, step4=STEP4):
        actions = _actions(step4)
        chat = _Chat(messages)
        monkeypatch.setattr(lh, 'get_registered_groupchat', lambda _s: chat)
        monkeypatch.setattr(rr, 'ledger_open_ask', lambda *a, **k: None)
        monkeypatch.setattr(lh, 'ledger_open_ask', lambda *a, **k: None)
        monkeypatch.setattr(rr, 'recorded_answers', lambda *a, **k: [])
        monkeypatch.setattr(rr, 'record_ask_delivered', lambda *a, **k: True)
        monkeypatch.setitem(rr.recipes, SESSION, {'actions': actions})
        monkeypatch.setitem(rr.user_tasks, SESSION, _Task(actions, aid, seen))
        monkeypatch.setattr(rr, '_reuse_request_is_a_person', lambda r: (
            bool(r) and not str(r).startswith('daemon_')))
        monkeypatch.setitem(rr.request_id_list, SESSION, request_id)
        monkeypatch.setitem(rr._reuse_turn_start, SESSION,
                            {'seed_text': messages[seed]['content']})
        rr._reuse_pending_reply.pop(SESSION, None)
        rr._reuse_resteer_counts.pop((SESSION, aid), None)
        rr._reuse_fab_pending.pop((SESSION, aid), None)
        rr._reuse_fab_choices.pop((SESSION, aid), None)
        return SimpleNamespace(rr=rr, chat=chat, app=app, aid=aid,
                               request_id=request_id, actions=actions)
    return _open


def _gate(s):
    """The fabrication gate's answer for the session's current action."""
    with s.app.app_context():
        return s.rr._reuse_fabricated_tools(SESSION, s.aid, s.chat, s.chat.agents)


def _walk(s, monkeypatch, rounds=4):
    """REUSE's advance on the current action, its writers recorded: what it
    committed (with the keyword arguments it passed), the states it forced,
    the re-steers it posted."""
    import core.llm_outbound_logger as lol
    rr = s.rr
    states, commits, waits, starts = [], [], [], []
    monkeypatch.setattr(rr, 'force_state_through_valid_path',
                        lambda up, a, st, why='', **k: states.append(st.name) or True)
    monkeypatch.setattr(rr, 'safe_set_state', lambda *a, **k: True)
    monkeypatch.setattr(rr, 'commit_verified_action_completion',
                        lambda up, a, ev, *x, **k: commits.append((ev, k)) or True)
    monkeypatch.setattr(rr, '_reuse_wait_for_the_person',
                        lambda up, a, why: waits.append(why) or True)
    for name in ('_stamp_action_evidence_watermark', '_stamp_action_result_vacuity'):
        monkeypatch.setattr(rr, name, lambda *a, **k: None)
    monkeypatch.setattr(rr, '_start_reuse_action',
                        lambda up, a, why='', *x, **k: starts.append(a))
    steers, pending, got = [], [], None
    with s.app.app_context(), lol.request_id_context(s.request_id):
        for _ in range(rounds):
            got = rr._advance_reuse_action(SESSION, s.aid, 'reuse-w1-completed', '95568353503')
            pending.append(list(rr._reuse_fab_pending.get((SESSION, s.aid)) or []))
            steers.append(rr._reuse_fab_steer_message(SESSION, s.aid))
            if got != (None, False) or states or commits or waits:
                break
    sends = [m for m in s.chat.messages
             if any((tc.get('function') or {}).get('name') == SEND
                    for tc in (m.get('tool_calls') or []))]
    return SimpleNamespace(got=got, commits=commits, states=states, waits=waits,
                           starts=starts, steers=[x for x in steers if x],
                           pending=pending, sends=sends)


def _commit(s, monkeypatch, evidence, step=None, **kwargs):
    """The REAL commit (lifecycle_hooks.commit_verified_action_completion) on
    ``evidence``, its ledger and state writers recorded: (accepted, the result
    it recorded, whether it promoted the outcome for learning)."""
    step = step or s.actions[s.aid - 1]['action']
    monkeypatch.setattr(lh, 'get_registered_ledger', lambda _u: SimpleNamespace(
        tasks={f'action_{s.aid}': SimpleNamespace(description=step, context={})}))
    monkeypatch.setattr(lh, 'get_action_state',
                        lambda *a, **k: lh.ActionState.STATUS_VERIFICATION_REQUESTED)
    monkeypatch.setattr(lh, 'verdict_names_another_action', lambda *a, **k: None)
    monkeypatch.setattr(lh, 'validate_state_transition', lambda *a, **k: True)
    monkeypatch.setattr(lh, '_record_verifier_evidence', lambda *a, **k: True)
    results, promoted = [], []
    monkeypatch.setattr(lh, 'safe_set_state',
                        lambda up, a, st, why='', result=None, **k: results.append(result) or True)
    monkeypatch.setattr(lh, '_promote_verified_outcome',
                        lambda *a, **k: promoted.append(a))
    with s.app.app_context():
        ok = lh.commit_verified_action_completion(SESSION, s.aid, evidence, 'walk', **kwargs)
    return ok, results, promoted


def _index_of(chat, cid):
    return next(i for i, m in enumerate(chat.messages)
                if m.get('role') == 'tool'
                and (m.get('tool_responses') or [{}])[0].get('tool_call_id') == cid)


# -- the live shape: action 4, nothing to ask -------------------------------

def _action4(*after, reads=None):
    return (reads if reads is not None else _reads()) + [_dispatch(4, STEP4), *after]


@_A1_DROPPED
def test_the_gate_does_not_demand_a_send_the_verdict_says_not_to_run(session):
    s = session(_action4(_verdict(4, not_run={SEND: WHY})), 4)
    assert _gate(s) == [], 'the verdict said the send should not run this time'


@_A1_DROPPED
def test_the_gate_logs_the_tool_as_not_run_and_never_as_run(session, caplog):
    s = session(_action4(_verdict(4, not_run={SEND: WHY})), 4)
    with caplog.at_level(logging.INFO):
        _gate(s)
    lines = [r.getMessage() for r in caplog.records if '[FAB-GUARD]' in r.getMessage()]
    assert any(f'not_run by verdict: {SEND}: {WHY}' in x for x in lines), lines
    summary = [x for x in lines if 'executed=' in x]
    assert summary and all(f"'{SEND}'" not in x.split('executed=')[1].split(';')[0]
                           for x in summary), summary


@_A1_DROPPED
def test_action_4_advances_with_no_send_and_records_not_run(session, monkeypatch):
    """The live shape, end to end: on HEAD the gate refused it (pending held
    the send) and the re-steer ordered the greeting.  Now it advances to
    action 5 with no send; its receipt is this turn's newest read, kind
    not_run, and the real commit records "not run: <tool>: <why>" and
    promotes nothing for learning."""
    s = session(_action4(_verdict(4, not_run={SEND: WHY},
                                  message='User already has all information.')), 4)
    run = _walk(s, monkeypatch)
    assert run.pending[0] == [], run.pending
    assert not run.steers and not run.sends, vars(run)
    assert not run.states and run.got == (5, True), vars(run)
    assert len(run.commits) == 1, run.commits
    evidence, kwargs = run.commits[0]
    assert evidence['kind'] == 'not_run', evidence
    assert evidence['not_run'] == {SEND: WHY}, evidence
    assert evidence['message_index'] == _index_of(s.chat, 'r3'), evidence
    ok, results, promoted = _commit(s, monkeypatch, evidence, **kwargs)
    assert ok is True
    assert results == [f'not run: {SEND}: {WHY}'], results
    assert promoted == [], 'a step that did not run is no outcome to learn from'


# -- guards: the gate ----------------------------------------------------------

def test_a_completed_greeting_with_nothing_sent_is_still_refused(session, monkeypatch):
    """Action 5's shape (07:32:51): completed, no not_run, no send.  Refused
    and re-steered exactly as before, though action 4's verdict excused it."""
    s = session(_reads() + [_dispatch(4, STEP4), _verdict(4, not_run={SEND: WHY}),
                            _dispatch(5, STEP5), _verdict(5)], 5)
    run = _walk(s, monkeypatch, rounds=1)
    assert run.pending[0] == [SEND], run.pending
    assert f'@Helper call {SEND} now with real arguments' in run.steers[0], run.steers
    assert not run.commits


def test_a_not_run_naming_a_tool_the_step_does_not_name_is_ignored(session):
    s = session(_reads() + [_dispatch(5, STEP5),
                            _verdict(5, not_run={'get_data_by_key': 'read already'})], 5)
    assert _gate(s) == [SEND]


def test_a_not_run_before_this_actions_latest_dispatch_is_ignored(session):
    """A verdict with not_run, then action 4 dispatched again (a re-steer
    re-posts the order), then a verdict without it: the current verdict has
    no not_run, so the send is owed."""
    s = session(_action4(_verdict(4, not_run={SEND: WHY}), _dispatch(4, STEP4),
                         _verdict(4)), 4)
    assert _gate(s) == [SEND]


def test_a_not_run_in_an_earlier_actions_verdict_is_ignored(session):
    msgs = _reads()
    msgs[-1] = _verdict(3, not_run={SEND: WHY})
    s = session(msgs + [_dispatch(4, STEP4), _verdict(4)], 4)
    assert _gate(s) == [SEND]


def test_the_newest_verdict_after_the_dispatch_is_the_current_one(session):
    s = session(_action4(_verdict(4, not_run={SEND: WHY}), _verdict(4)), 4)
    assert _gate(s) == [SEND]


@_A1_DROPPED
def test_the_verdicts_own_action_id_is_not_read(session):
    """25 of 65 live verdicts for action 4 carried action_id 24
    (_reuse_latest_verdict): the position decides, not the number."""
    s = session(_action4(_verdict(24, not_run={SEND: WHY})), 4)
    assert _gate(s) == []


def test_a_not_run_with_no_reason_is_ignored(session):
    s = session(_action4(_verdict(4, not_run={SEND: '  '})), 4)
    assert _gate(s) == [SEND]


def test_a_not_run_on_a_pending_verdict_is_ignored(session):
    s = session(_action4(_verdict(4, not_run={SEND: WHY}, status='pending')), 4)
    assert _gate(s) == [SEND]


def test_a_not_run_with_no_read_this_turn_is_refused_as_before(session, monkeypatch):
    """(c): the reads were an earlier turn's; this turn started at action 4.
    No read this turn shows the condition, so the send is demanded and
    re-steered exactly as before."""
    msgs = _reads() + [_seed(4, STEP4, words='Hi'), _verdict(4, not_run={SEND: WHY})]
    s = session(msgs, 4, seed=len(msgs) - 2)
    run = _walk(s, monkeypatch, rounds=1)
    assert run.pending[0] == [SEND] and not run.commits, vars(run)
    assert f'@Helper call {SEND} now with real arguments' in run.steers[0], run.steers


def test_a_missing_key_is_no_proof_that_nothing_is_missing(session):
    """(c): the 12-01 shape: every read came back "Key not found".  The
    condition holds (the details ARE missing), so a not_run is unsupported
    and the send is owed."""
    s = session(_action4(_verdict(4, not_run={SEND: WHY}),
                         reads=_reads(values=(NOT_FOUND, NOT_FOUND, NOT_FOUND))), 4)
    assert _gate(s) == [SEND]


@_A1_DROPPED
def test_the_resteer_names_only_the_tools_still_owed(session, monkeypatch):
    """A step naming a save and the send: the send is excused, the save never
    ran.  The save is refused and the re-steer names it alone, in today's
    words."""
    step = ('save_data_in_memory: the child_name; then send_message_to_user: '
            'if child_name is missing, ask the parent for it')
    s = session(_action4(_verdict(4, not_run={SEND: 'the name is saved'})), 4, step4=step)
    run = _walk(s, monkeypatch, rounds=1)
    assert run.pending[0] == ['save_data_in_memory'], run.pending
    assert run.steers[0].endswith(
        'the tool(s) save_data_in_memory did not produce a real result — either '
        'they were never called, or they ran and returned a failure. Do not report '
        'this action as completed. @Helper call save_data_in_memory now with real '
        'arguments and report the actual returned result verbatim. If the tool '
        'reports a failure, say so plainly and do not claim the action succeeded.'), run.steers


@_A1_DROPPED
def test_a_step_whose_other_tool_ran_completes_on_that_tools_receipt(session, monkeypatch):
    """The save ran and the send is excused: the receipt is the save, a
    tool_receipt, as before; the commit gate is unchanged for it."""
    step = ('save_data_in_memory: the child_name; then send_message_to_user: '
            'if child_name is missing, ask the parent for it')
    s = session(_action4(_call('v1', 'save_data_in_memory', {'key': 'child_name', 'value': 'Zoey'}),
                         _result('v1', 'Saved at child_name: "Zoey"'),
                         _verdict(4, not_run={SEND: 'the name is saved'})), 4, step4=step)
    run = _walk(s, monkeypatch)
    assert len(run.commits) == 1 and not run.states and not run.sends, vars(run)
    evidence, kwargs = run.commits[0]
    assert evidence['kind'] == 'tool_receipt', evidence
    assert evidence['message_index'] == _index_of(s.chat, 'v1'), evidence
    ok, results, promoted = _commit(s, monkeypatch, evidence, **kwargs)
    assert ok is True and promoted, (ok, results, promoted)


# -- guards: the commit gate -------------------------------------------------

def _not_run_evidence(s, cid, not_run=None):
    return {'message_index': _index_of(s.chat, cid), 'kind': 'not_run',
            'not_run': {SEND: WHY} if not_run is None else not_run}


def _turn_start(s):
    return lambda msgs: s.rr._reuse_turn_seed_index(SESSION, msgs)


@_A1_DROPPED
def test_a_bookkeeping_read_is_still_no_tool_receipt(session, monkeypatch):
    """Rule 2: only the not_run kind admits a read.  The same read cited as a
    tool_receipt for the send step is refused, as before."""
    s = session(_action4(_verdict(4, not_run={SEND: WHY})), 4)
    ok, _r, _p = _commit(s, monkeypatch, {'message_index': _index_of(s.chat, 'r3'),
                                          'kind': 'tool_receipt'},
                         turn_start=_turn_start(s))
    assert ok is False


def test_the_commit_gate_refuses_a_not_run_without_its_turn(session, monkeypatch):
    """No turn start known (CREATE passes none): no not_run citation."""
    s = session(_action4(_verdict(4, not_run={SEND: WHY})), 4)
    ok, _r, _p = _commit(s, monkeypatch, _not_run_evidence(s, 'r3'))
    assert ok is False


@_A1_DROPPED
def test_the_commit_gate_refuses_a_read_from_before_the_turn(session, monkeypatch):
    msgs = _reads() + [_seed(4, STEP4, words='Hi'), _verdict(4, not_run={SEND: WHY})]
    s = session(msgs, 4, seed=len(msgs) - 2)
    ok, _r, _p = _commit(s, monkeypatch, _not_run_evidence(s, 'r3'),
                         turn_start=_turn_start(s))
    assert ok is False


@_A1_DROPPED
def test_the_commit_gate_refuses_a_not_run_citing_what_is_not_a_read(session, monkeypatch):
    """(c): a not_run citing the greeting the agent sent is no proof."""
    s = session(_action4(_call('g1', SEND, {'text': 'Hello Zoey!', 'expects_reply': False}),
                         _result('g1', 'Message sent successfully to user with request_id: '
                                       'msg_1796262763851_0c92sg'),
                         _verdict(4, not_run={SEND: WHY})), 4)
    ok, _r, _p = _commit(s, monkeypatch, _not_run_evidence(s, 'g1'),
                         turn_start=_turn_start(s))
    assert ok is False


@_A1_DROPPED
def test_the_commit_gate_refuses_a_missing_key_read(session, monkeypatch):
    s = session(_action4(_verdict(4, not_run={SEND: WHY}),
                         reads=_reads(values=('Zoey', 'Tamil', NOT_FOUND))), 4)
    ok, _r, _p = _commit(s, monkeypatch, _not_run_evidence(s, 'r3'),
                         turn_start=_turn_start(s))
    assert ok is False


@_A1_DROPPED
def test_the_commit_gate_refuses_a_not_run_that_leaves_a_named_tool_owed(session, monkeypatch):
    s = session(_action4(_verdict(4, not_run={SEND: WHY})), 4)
    for not_run in ({}, {'save_data_in_memory': WHY}, {SEND: ''}):
        ok, _r, _p = _commit(s, monkeypatch, _not_run_evidence(s, 'r3', not_run),
                             turn_start=_turn_start(s))
        assert ok is False, not_run


@_A1_DROPPED
def test_the_verdict_alone_is_never_the_receipt(session, monkeypatch):
    s = session(_action4(_verdict(4, not_run={SEND: WHY})), 4)
    ev = {'message_index': len(s.chat.messages) - 1, 'kind': 'not_run',
          'not_run': {SEND: WHY}}
    ok, _r, _p = _commit(s, monkeypatch, ev, turn_start=_turn_start(s))
    assert ok is False


# -- one key, read by the prompt and the readers -----------------------------

@_A1_DROPPED
def test_one_key_for_the_prompt_and_the_readers():
    import inspect
    import core.constants as cc
    import hartos.reuse_recipe as rr
    assert cc.VERDICT_NOT_RUN_KEY == 'not_run'
    assert f'"{cc.VERDICT_NOT_RUN_KEY}"' in cc.VERDICT_NOT_RUN_RULE
    for module in (rr, lh):
        src = inspect.getsource(module)
        # Spelled once, in core.constants; both readers import it.
        assert "'not_run'" not in src and '"not_run"' not in src, module.__name__
        assert 'VERDICT_NOT_RUN_KEY' in src, module.__name__
    # REUSE's verifier is told the rule (CREATE's verifier text is its own,
    # and nothing in CREATE reads the field).
    assert 'VERDICT_NOT_RUN_RULE' in inspect.getsource(rr)
