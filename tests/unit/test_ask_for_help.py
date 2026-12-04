"""_ask_for_help: the one place the create loop asks for help (#106).

Both outer-loop exits (the NEEDS-INPUT escape and the user-input gate), and a
loop-break on an unverified action through that gate, end in _ask_for_help.  A
live user is asked directly (_needs_input_reply), and a step the gate did not
already hold is held for her answer (_hold_for_the_person).  On an
autonomous run nobody reads a question, so the action is held as waiting
(PENDING, which the ledger records as BLOCKED, with blocked_reason
input_required) and the goal that dispatched the turn is parked with the ask
through GoalManager.escalate_goal, where the owner and the co-pilot see it.

Extract-and-exec, like test_needs_input_escape (importing create_recipe hangs
a bare pytest env): the two functions run against stand-ins for the modules
and names they use.  core.chat_client is the real module.

    python -m pytest tests/unit/test_ask_for_help.py --noconftest -q
"""
import ast
import contextlib
import logging
import os
import sys
import types
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
_SRC_PATH = os.path.join(ROOT, 'hartos/create_recipe.py')


class _State:
    def __init__(self, value):
        self.value = value


ASSIGNED = _State('assigned')
IN_PROGRESS = _State('in_progress')
PENDING = _State('pending')


_HOOKS_PATH = os.path.join(ROOT, 'hartos/lifecycle_hooks.py')
_HELPER_PATH = os.path.join(ROOT, 'hartos/helper.py')

#: What the stand-in hold reply answers: the held step's own question.
_QUESTION = 'Which three sources should I use?'


def _strip_tool_prefix():
    """helper.strip_authored_tool_prefix as it ships, lifted like the
    hand-off below: the creator line names a step by its words without the
    plan's tool syntax."""
    import re
    tree = ast.parse(open(_HELPER_PATH, encoding='utf-8').read())
    nodes = [n for n in tree.body
             if (isinstance(n, ast.FunctionDef) and n.name == 'strip_authored_tool_prefix')
             or (isinstance(n, ast.Assign)
                 and any(getattr(t, 'id', None) == 'TOOL_IDENT_RE' for t in n.targets))]
    ns = {'re': re}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), _HELPER_PATH, 'exec'), ns)
    return ns['strip_authored_tool_prefix']


def _functions(names):
    tree = ast.parse(open(_SRC_PATH, encoding='utf-8').read())
    wanted = {'_needs_input_reply', '_ask_for_help', '_hold_for_the_person'}
    nodes = [n for n in tree.body
             if isinstance(n, ast.FunctionDef) and n.name in wanted]
    assert {n.name for n in nodes} == wanted, 'helpers missing from create_recipe'
    ns = dict(names)
    # The hand-off _ask_for_help shares with REUSE (Part B), lifted from
    # lifecycle_hooks as it ships, so the record it writes is the real one.
    # Before Part B _ask_for_help escalated inline and there is none to lift.
    hooks = ast.parse(open(_HOOKS_PATH, encoding='utf-8').read())
    hand_off = [n for n in hooks.body if isinstance(n, ast.FunctionDef)
                and n.name == 'hand_goal_to_its_person']
    ns.setdefault('logger', logging.getLogger('test_ask_for_help'))
    if hand_off:
        exec(compile(ast.Module(body=hand_off, type_ignores=[]), _HOOKS_PATH, 'exec'), ns)
    # The step's window as the shipping code finds it: its latest dispatch
    # marker (lifecycle_hooks.latest_dispatch_index, the one parser).
    import re
    import typing
    window = [n for n in hooks.body
              if (isinstance(n, ast.FunctionDef)
                  and n.name in ('dispatch_action_id', 'latest_dispatch_index'))
              or (isinstance(n, ast.Assign)
                  and any(getattr(t, 'id', None) == '_DISPATCH_MARKER' for t in n.targets))]
    ns.setdefault('re', re)
    ns.setdefault('Optional', typing.Optional)
    exec(compile(ast.Module(body=window, type_ignores=[]), _HOOKS_PATH, 'exec'), ns)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), _SRC_PATH, 'exec'), ns)
    return ns


def _names(state=IN_PROGRESS, task=None, tasks=None):
    """The create_recipe globals _ask_for_help reads, and a record of the
    state changes it asks for."""
    # The reply prefixes are the real constants: the hive worker recognises
    # the reply by them (core.agent_tools.is_help_pause).
    from core.constants import (
        HELP_EXPERT_REPLY_PREFIX, HELP_PAUSED_REPLY_PREFIX,
        USER_INPUT_GATE_AWAITING_REPLY, USER_INPUT_GATE_HUMAN_REQUIRED,
        USER_INPUT_GATE_RECOVERABLE_STALL)
    states, holds, hold_replies, asks_recorded = [], [], [], []
    ledgers = {'7_1': types.SimpleNamespace(tasks={'action_2': task})} if task else {}
    return states, {
        # The reply to a step that asked and waits (lifecycle_hooks
        # .held_step_reply, the ONE hold-reply rule): the step's question.
        'hold_replies': hold_replies,
        'held_step_reply': (lambda up, aid, flow, messages=None:
                            hold_replies.append((up, aid, flow)) or _QUESTION),
        # No question on the step's record or in its window unless a test
        # gives one (lifecycle_hooks.held_step_question).
        'held_step_question': lambda up, aid, flow, messages=None: '',
        'helper_fun': types.SimpleNamespace(
            strip_authored_tool_prefix=_strip_tool_prefix()),
        'HELP_PAUSED_REPLY_PREFIX': HELP_PAUSED_REPLY_PREFIX,
        'HELP_EXPERT_REPLY_PREFIX': HELP_EXPERT_REPLY_PREFIX,
        'USER_INPUT_GATE_AWAITING_REPLY': USER_INPUT_GATE_AWAITING_REPLY,
        # The hold a live person's ask gets (_hold_for_the_person): the gate's
        # kind, its terminal rule, and the wait recorded in both lifecycle
        # authorities; `holds` records each mark_action_waiting_for_user.
        'USER_INPUT_GATE_HUMAN_REQUIRED': USER_INPUT_GATE_HUMAN_REQUIRED,
        'USER_INPUT_GATE_RECOVERABLE_STALL': USER_INPUT_GATE_RECOVERABLE_STALL,
        'is_terminal_state': lambda s: False,
        'holds': holds,
        'mark_action_waiting_for_user': (
            lambda up, aid, reason, flow=None, asked_in=None, question=None:
            holds.append((up, aid, reason, flow, asked_in)) or True),
        # The question the hold keeps on its record (the step's window holds
        # none in these tests; test_create_records_the_question_it_asked
        # covers the record).
        'step_question_text': lambda up, aid, messages=None: '',
        'request_id_list': {'7_1': 'her-request-1'},
        # _ask_for_help reads the gate's kind off the session's task (G8).
        'user_tasks': tasks if tasks is not None else {},
        'user_ledgers': ledgers,
        'get_action_state': lambda up, aid: state,
        'safe_set_state': (lambda up, aid, s, reason='':
                           states.append((aid, s.value, reason)) or True),
        'ActionState': types.SimpleNamespace(
            ASSIGNED=ASSIGNED, IN_PROGRESS=IN_PROGRESS, PENDING=PENDING),
        'get_current_flow': lambda up: 0,
        'current_app': types.SimpleNamespace(
            logger=logging.getLogger('test_ask_for_help')),
        # The step's window (Part B): no session group chat here, so no
        # question unless a test gives one.
        'get_registered_groupchat': lambda up: None,
        'window_question': lambda messages, action_id, answers=(): None,
        'recorded_answers': lambda up, aid, flow=None: [],
        # A background step's question is recorded as asked through its
        # goal's card (B2b, lifecycle_hooks.record_ask_delivered), recorded.
        'asks_recorded': asks_recorded,
        'record_ask_delivered': (
            lambda up, aid, rid, index, flow, via=None, question=None:
            asks_recorded.append((up, aid, rid, index, flow, via, question)) or True),
    }


_REUSE_PATH = os.path.join(ROOT, 'hartos/reuse_recipe.py')


def _verdict_readers():
    """reuse_recipe's verdict readers as they ship (_reuse_latest_verdict,
    _reuse_parsed_verdict and its tail bound), lifted like the hand-off:
    importing reuse_recipe pulls in the whole pipeline.  retrieve_json stands
    in as json.loads: the verdicts here are plain JSON, and retrieve_json's
    repairs are its own concern."""
    import json
    tree = ast.parse(open(_REUSE_PATH, encoding='utf-8').read())
    nodes = [n for n in tree.body
             if (isinstance(n, ast.FunctionDef)
                 and n.name in ('_reuse_latest_verdict', '_reuse_parsed_verdict'))
             or (isinstance(n, ast.Assign)
                 and any(getattr(t, 'id', None) == '_REUSE_VERDICT_TAIL_SCAN'
                         for t in n.targets))]
    ns = {'retrieve_json': json.loads}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), _REUSE_PATH, 'exec'), ns)
    return types.SimpleNamespace(_reuse_latest_verdict=ns['_reuse_latest_verdict'],
                                 _reuse_parsed_verdict=ns['_reuse_parsed_verdict'])


def _modules(autonomous, request_id='daemon_goal-7', escalate=None):
    @contextlib.contextmanager
    def _session(commit=False):
        yield 'db'
    return {
        'hartos.reuse_recipe': _verdict_readers(),
        'integrations.agent_engine.dispatch': types.SimpleNamespace(
            is_current_request_autonomous=lambda: autonomous),
        'hartos.threadlocal': types.SimpleNamespace(
            thread_local_data=types.SimpleNamespace(
                get_request_id=lambda: request_id)),
        'integrations.agent_engine.goal_manager': types.SimpleNamespace(
            GoalManager=types.SimpleNamespace(
                escalate_goal=escalate or (lambda *a: {'success': True}))),
        'integrations.social.models': types.SimpleNamespace(db_session=_session),
    }


def test_a_live_user_is_asked_the_question_as_before():
    states, names = _names()
    ns = _functions(names)
    escalate = mock.Mock()
    with mock.patch.dict(sys.modules, _modules(autonomous=False, escalate=escalate)):
        reply = ns['_ask_for_help']('7_1', 1, 2, 'Collect the sources', 'it looped')
    assert reply == ns['_needs_input_reply'](2, 'Collect the sources')
    escalate.assert_not_called()
    assert states == [], 'a live user answers; the action is left as it was'


def test_a_live_user_whose_step_already_asked_is_told_it_waits():
    """G8: a `completed` + `no` step has already asked (its send went out),
    so the turn does not say it "isn't coming together" (hartos-00's mutant
    M8 survived without this); it answers with the step's own question (the
    ONE hold-reply rule, 2026-11-26: it said "Step 2 ... is waiting for your
    reply before I continue")."""
    from core.constants import USER_INPUT_GATE_AWAITING_REPLY
    from tests.unit.module_swap import swap_modules
    # The gate sets the action and the kind together (state_transition).
    task = types.SimpleNamespace(_needs_user_input_action_id=2,
                                 _needs_user_input_kind=USER_INPUT_GATE_AWAITING_REPLY)
    states, names = _names(tasks={'7_1': task})
    ns = _functions(names)
    with swap_modules(_modules(autonomous=False)):
        reply = ns['_ask_for_help']('7_1', 1, 2, 'Collect the sources', 'it looped')
    assert reply == _QUESTION, reply
    assert names['hold_replies'] == [('7_1', 2, 0)]
    assert states == []
    # The gate's own hold stands: no second wait, its kind kept.
    assert names['holds'] == []
    assert task._needs_user_input_kind == USER_INPUT_GATE_AWAITING_REPLY


def test_a_live_user_whose_step_put_its_question_to_her_is_told_it_waits():
    """Live 2026-11-18 18:09 IST, email agent 1794820266612 on the local 4B
    (a test account): step 2 sent its draft asking for her review, then the
    loop told her the step "isn't coming together" and asked how it should
    work.  The step's question is open in its window, so the step waits for
    her reply, whatever kind the gate recorded."""
    from core.constants import USER_INPUT_GATE_HUMAN_REQUIRED
    from tests.unit.module_swap import swap_modules
    task = types.SimpleNamespace(_needs_user_input_action_id=2,
                                 _needs_user_input_kind=USER_INPUT_GATE_HUMAN_REQUIRED)
    states, names = _names(tasks={'7_1': task})
    draft = "Here's a short plain text email draft for your review. Any changes?"
    names['get_registered_groupchat'] = lambda up: types.SimpleNamespace(messages=['seed'])
    names['window_question'] = lambda messages, action_id, answers=(): (
        (0, draft) if action_id == 2 else None)
    ns = _functions(names)
    with swap_modules(_modules(autonomous=False)):
        reply = ns['_ask_for_help']('7_1', 1, 2, 'Generate and display the email', 'it looped')
    assert reply == _QUESTION, reply
    assert "isn't coming together" not in reply, reply
    assert states == []


def test_a_live_users_step_with_no_open_question_still_asks_how_it_should_work():
    """The other side: a step that put nothing to her still says it is not
    coming together and asks her how it should work."""
    from core.constants import USER_INPUT_GATE_HUMAN_REQUIRED
    from tests.unit.module_swap import swap_modules
    task = types.SimpleNamespace(_needs_user_input_action_id=2,
                                 _needs_user_input_kind=USER_INPUT_GATE_HUMAN_REQUIRED)
    states, names = _names(tasks={'7_1': task})
    names['get_registered_groupchat'] = lambda up: types.SimpleNamespace(messages=['seed'])
    ns = _functions(names)
    with swap_modules(_modules(autonomous=False)):
        reply = ns['_ask_for_help']('7_1', 1, 2, 'Generate and display the email', 'it looped')
    assert reply == ns['_needs_input_reply'](2, 'Generate and display the email')


def test_a_live_users_step_is_held_for_her_answer():
    """Review of 4bcad9583, finding 2: an ask the gate did not raise (the
    attempts bound on a freed run) holds the step the way the gate does, so
    her next message is taken as its answer.  A `pending` verdict left the
    step PENDING; the ledger blocks a running task, so it is resumed first."""
    from core.constants import USER_INPUT_GATE_HUMAN_REQUIRED
    from tests.unit.module_swap import swap_modules
    task = types.SimpleNamespace()
    states, names = _names(state=PENDING, tasks={'7_1': task})
    ns = _functions(names)
    escalate = mock.Mock()
    with swap_modules(_modules(autonomous=False, escalate=escalate)):
        reply = ns['_ask_for_help']('7_1', 1, 2, 'Collect the sources',
                                    'it did not complete after 3 attempts')
    assert reply == ns['_needs_input_reply'](2, 'Collect the sources')
    escalate.assert_not_called()
    assert (task._needs_user_input_action_id,
            task._needs_user_input_kind) == (2, USER_INPUT_GATE_HUMAN_REQUIRED)
    assert states == [(2, 'in_progress', 'held for the person')]
    assert names['holds'] == [(
        '7_1', 2, 'asked the person: it did not complete after 3 attempts',
        0, 'her-request-1')]


def test_a_step_the_loop_break_flagged_is_held_for_her():
    """Review of 5dfba1d2a (Medium): the loop-break flags its step
    (RECOVERABLE_STALL) and holds nothing.  On her turn the step is held for
    her, and the kind becomes the person's: there is no expert to retry it."""
    from core.constants import (USER_INPUT_GATE_HUMAN_REQUIRED,
                                USER_INPUT_GATE_RECOVERABLE_STALL)
    from tests.unit.module_swap import swap_modules
    task = types.SimpleNamespace(
        _needs_user_input_action_id=2,
        _needs_user_input_kind=USER_INPUT_GATE_RECOVERABLE_STALL)
    states, names = _names(tasks={'7_1': task})
    ns = _functions(names)
    with swap_modules(_modules(autonomous=False)):
        reply = ns['_ask_for_help']('7_1', 1, 2, 'Collect the sources',
                                    'the conversation looped without finishing it')
    assert reply == ns['_needs_input_reply'](2, 'Collect the sources')
    assert task._needs_user_input_kind == USER_INPUT_GATE_HUMAN_REQUIRED
    assert names['holds'] == [(
        '7_1', 2, 'asked the person: the conversation looped without finishing it',
        0, 'her-request-1')]


def test_a_finished_step_is_not_held_for_her():
    """A terminal step waits for nobody (_should_block_on_user_input's rule)."""
    from tests.unit.module_swap import swap_modules
    task = types.SimpleNamespace()
    states, names = _names(tasks={'7_1': task})
    names['is_terminal_state'] = lambda s: True
    ns = _functions(names)
    with swap_modules(_modules(autonomous=False)):
        ns['_ask_for_help']('7_1', 1, 2, 'Collect the sources', 'it looped')
    assert getattr(task, '_needs_user_input_action_id', None) is None
    assert states == [] and names['holds'] == []


def test_an_autonomous_run_parks_the_goal_and_holds_the_action():
    task = types.SimpleNamespace(blocked_reason=None)
    task.set_blocked_reason = lambda r: setattr(task, 'blocked_reason', r)
    states, names = _names(task=task)
    ns = _functions(names)
    asks = []

    def escalate(db, goal_id, escalation):
        asks.append((db, goal_id, escalation))
        return {'success': True}
    with mock.patch.dict(sys.modules, _modules(autonomous=True, escalate=escalate)):
        reply = ns['_ask_for_help']('7_1', 1, 2, 'Collect the sources', 'it looped')
    assert [(db, g, e['action_id'], e['reason'], e['tried'])
            for db, g, e in asks] == [('db', 'goal-7', 2, 'it looped', ['local'])]
    assert asks[0][2]['action'] == 'Collect the sources'
    # What the daemon needs to find the action's banked recipe (#106d).
    assert (asks[0][2]['user_prompt'], asks[0][2]['prompt_id'],
            asks[0][2]['flow']) == ('7_1', 1, 0)
    assert task.blocked_reason == 'input_required'
    assert states == [(2, 'pending', 'asked for help: it looped')]
    assert reply.startswith('Paused for help: step 2'), reply


def test_a_step_whose_window_asked_hands_the_question_to_the_goals_person():
    """Part B: on an autonomous run whose step put a question out, the
    hand-off carries it as ``ask``, so escalate_goal sends it to the goal's
    person instead of the expert model first.  The same record shape REUSE
    writes (lifecycle_hooks.hand_goal_to_its_person, lifted as it ships)."""
    task = types.SimpleNamespace(blocked_reason=None)
    task.set_blocked_reason = lambda r: setattr(task, 'blocked_reason', r)
    states, names = _names(task=task)
    window = [{'role': 'tool'}]
    names['get_registered_groupchat'] = lambda up: types.SimpleNamespace(messages=window)
    names['window_question'] = (
        lambda messages, action_id, answers=(): (0, 'Which topic should I cover?')
        if messages != window or action_id != 2 else (0, 'Which topic next?'))
    ns = _functions(names)
    asks = []
    with mock.patch.dict(sys.modules, _modules(
            autonomous=True,
            escalate=lambda db, g, e: asks.append(e) or {'success': True})):
        ns['_ask_for_help']('7_1', 1, 2, 'Ask the learner the topic', 'it asked')
    assert [e.get('ask') for e in asks] == ['Which topic next?']
    # Recorded as asked through the goal's card, in the goal's turn (B2b).
    assert names['asks_recorded'] == [
        ('7_1', 2, 'daemon_goal-7', 0, 0, 'escalation', 'Which topic next?')]
    assert {k for k in asks[0]} == {'action_id', 'action', 'reason', 'tried',
                                    'user_prompt', 'prompt_id', 'flow', 'ask'}


_DISPATCH_2 = 'Execute Action 2: Collect the sources'   # this step's order, as dispatched


def _hand_off_reason(window, reason):
    """The reason an autonomous run's hand-off writes into the goal's record,
    which escalate_goal puts in the "Needs help: ..." notice to its person."""
    task = types.SimpleNamespace(blocked_reason=None)
    task.set_blocked_reason = lambda r: setattr(task, 'blocked_reason', r)
    states, names = _names(task=task)
    names['get_registered_groupchat'] = lambda up: types.SimpleNamespace(messages=window)
    ns = _functions(names)
    asks = []
    with mock.patch.dict(sys.modules, _modules(
            autonomous=True,
            escalate=lambda db, g, e: asks.append(e) or {'success': True})):
        ns['_ask_for_help']('7_1', 1, 2, 'Collect the sources', reason)
    assert len(asks) == 1, asks
    return asks[0]['reason']


def test_a_hand_off_carries_what_the_verifier_says_is_missing():
    """B2 (owner 2026-12-01, D2: "owner receives the questions always in
    plain words but agents shd propose a way to fix it").  The goal's person
    read only the internal cause: on this desktop, "Needs help: action 1
    (...) could not be done autonomously: it did not complete after 3
    attempts" (6 rows since 7 Nov).  The StatusVerifier's pending verdict
    states "the missing evidence or user input", and the step's window still
    holds it, after the nudge that followed it."""
    import json
    verdict = {'status': 'pending', 'action_id': 2,
               'message': 'The search refused the key: a working search API key is needed.'}
    window = [{'content': _DISPATCH_2},
              {'content': 'Searching now.'},
              {'content': json.dumps(verdict)},
              {'content': 'You should continue with the action.'}]
    assert _hand_off_reason(window, 'it did not complete after 3 attempts') == (
        'it did not complete after 3 attempts. The agent says: The search '
        'refused the key: a working search API key is needed.')


def test_a_hand_off_after_a_completed_verdict_carries_its_fallback():
    """A completed verdict the gate did not accept carries the verifier's
    proposed recovery in fallback_action ("NEVER leave empty"), not in its
    message, which says the step is done."""
    import json
    verdict = {'status': 'completed', 'action_id': 2, 'message': 'Sources collected.',
               'fallback_action': 'Search again with the official site as the source.'}
    window = [{'content': _DISPATCH_2}, {'content': json.dumps(verdict)}]
    assert _hand_off_reason(window, 'the step made no progress') == (
        'the step made no progress. The agent says: Search again with the '
        'official site as the source.')


def test_a_hand_off_with_no_verdict_in_the_window_says_the_cause_as_before():
    window = [{'content': _DISPATCH_2}, {'content': 'Searching now.'}]
    assert _hand_off_reason(window, 'it looped') == 'it looped'


def test_the_step_befores_verdict_is_never_this_steps_words():
    """Review rv_8e57 F1: after [ADVANCE] the step before's verdict stays
    last in the log (measured on central 2026-09-13, #101).  A step that
    wrote no verdict of its own must not hand its person the step before's
    proposal as if it were its own; only this step's window counts, from its
    latest dispatch on.  With no dispatch of this step at all, nothing is
    added either."""
    import json
    before = {'status': 'completed', 'action_id': 1, 'message': 'Step 1 done.',
              'fallback_action': 'Retry the web search for step 1.'}
    window = [{'content': 'Execute Action 1: Search the web'},
              {'content': json.dumps(before)},
              {'content': _DISPATCH_2},
              {'content': 'Searching now.'}]
    assert _hand_off_reason(window, 'it looped') == 'it looped'
    assert _hand_off_reason(window[:2], 'it looped') == 'it looped'


def _persons_reply(window, reason='it did not complete after 3 attempts'):
    """What _ask_for_help answers on the person's own turn, for a step the
    gate already holds for her, whose window is ``window``."""
    from core.constants import USER_INPUT_GATE_HUMAN_REQUIRED
    from tests.unit.module_swap import swap_modules
    task = types.SimpleNamespace(_needs_user_input_action_id=2,
                                 _needs_user_input_kind=USER_INPUT_GATE_HUMAN_REQUIRED)
    states, names = _names(tasks={'7_1': task})
    names['get_registered_groupchat'] = lambda up: types.SimpleNamespace(messages=window)
    ns = _functions(names)
    with swap_modules(_modules(autonomous=False)):
        reply = ns['_ask_for_help']('7_1', 1, 2, 'Collect the sources', reason)
    assert states == [], 'her turn leaves the action as it was'
    return ns, reply


def test_a_live_users_step_that_could_not_finish_says_what_the_agent_says():
    """D2 (owner 2026-12-01: "owner receives the questions always in plain
    words but agents shd propose a way to fix it").  B2 gave the verdict's
    proposal to a background goal's person only; on her own turn she was
    told the step "isn't coming together from what I have so far".  Now the
    StatusVerifier's verdict in the step's window reaches her too, and the
    ask how the step should work stays."""
    import json
    verdict = {'status': 'pending', 'action_id': 2,
               'message': 'The search refused the key: a working search API key is needed'}
    window = [{'content': _DISPATCH_2},
              {'content': 'Searching now.'},
              {'content': json.dumps(verdict)},
              {'content': 'You should continue with the action.'}]
    ns, reply = _persons_reply(window)
    assert reply == (
        'I need your input to finish building this agent. Step 2 ("Collect the '
        'sources") could not be finished. The agent says: The search refused '
        'the key: a working search API key is needed. Tell me more about how '
        "this step should work, and I'll continue building from there."), reply
    assert "isn't coming together" not in reply


def test_a_live_users_step_with_no_verdict_of_its_own_says_it_as_before():
    """Only this step's own verdict is quoted (rv_8e57 F1, the same read as
    the hand-off's): the step before's proposal is not, and with none the
    line is today's."""
    import json
    before = {'status': 'completed', 'action_id': 1, 'message': 'Step 1 done.',
              'fallback_action': 'Retry the web search for step 1.'}
    window = [{'content': 'Execute Action 1: Search the web'},
              {'content': json.dumps(before)},
              {'content': _DISPATCH_2},
              {'content': 'Searching now.'}]
    ns, reply = _persons_reply(window)
    assert reply == ns['_needs_input_reply'](2, 'Collect the sources'), reply
    assert "isn't coming together from what I have so far" in reply


def test_a_node_with_an_expert_hands_the_step_to_it():
    """#106d: escalate_goal hands the action to this node's expert model
    first; the reply says so and the action waits for that turn."""
    states, names = _names()
    ns = _functions(names)
    with mock.patch.dict(sys.modules, _modules(
            autonomous=True,
            escalate=lambda *a: {'success': True, 'stage': 'expert'})):
        reply = ns['_ask_for_help']('7_1', 1, 2, 'Collect the sources', 'it looped')
    assert reply.startswith('Handed to the expert model: step 2'), reply
    assert states[-1][1] == 'pending'


def test_an_action_that_never_started_passes_through_in_progress():
    """ASSIGNED has no edge to PENDING in the state machine."""
    states, names = _names(state=ASSIGNED)
    ns = _functions(names)
    with mock.patch.dict(sys.modules, _modules(autonomous=True)):
        ns['_ask_for_help']('7_1', 1, 2, 'x', 'r')
    assert [s for _, s, _ in states] == ['in_progress', 'pending']


def test_a_turn_with_no_goal_still_holds_the_action():
    """A turn whose request id names no goal: the action is still held, and
    nothing is parked."""
    states, names = _names()
    ns = _functions(names)
    escalate = mock.Mock()
    with mock.patch.dict(sys.modules, _modules(autonomous=True, request_id='',
                                               escalate=escalate)):
        reply = ns['_ask_for_help']('7_1', 1, 2, 'x', 'r')
    escalate.assert_not_called()
    assert states[-1][1] == 'pending'
    assert reply.startswith('Paused for help')
