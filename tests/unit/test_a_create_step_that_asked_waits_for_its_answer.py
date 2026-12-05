"""A CREATE step whose send asked waits for its answer, whatever the verifier says.

Owner, 2026-12-04, verbatim: "with the flag gone the framework shd use
!(can this action be completed autonomously)".

An action cannot be completed autonomously while the step's own ask to its
person is still open: a delivered send that declared expects_reply true (or
declared nothing) with no answer yet (lifecycle_hooks.step_open_question), or
a consent card still open (step_open_card).  Owner 12-02: the ask is the one
answer per step; running alone and asking are two sides of one coin.  Whether
a send asks is the acting agent's own declaration (core.constants
.EXPECTS_REPLY_RULE).  Otherwise the verifier's status decides.

Retired here: the verifier's power to release a send its agent declared as
waiting (305ea825b, from the 12-01 words).  With it a "completed" + "yes"
verdict closed drill steps nobody had answered, the 10-30 failure where
invented answers were banked (the counts are in the design note,
D:/claude_scratch/99c39a1e/d3r/design.md).

The drill is the design's live-proof step.  D4 is the Einstein agent's
closing offer (installed build #18, 12-01): declared expects_reply false it
completes on the verifier's "completed"; declared true it waits for its
answer.

    venv/Scripts/python.exe -m pytest tests/unit/test_a_create_step_that_asked_waits_for_its_answer.py -q -p no:cacheprovider --noconftest
"""
import json

import pytest

pytest.importorskip('autogen', reason='autogen not installed')

from tests.unit.test_a_step_that_asked_is_not_banked_before_the_answer import (  # noqa: E402,F401
    _send, mock_flask_app, sample_config_json, selector, test_prompt_id,
    test_user_id)
from tests.unit.test_only_the_steps_open_ask_holds_its_verdict import (  # noqa: E402
    EINSTEIN, EINSTEIN_STEP, _through_the_completion_owner)

DRILL_STEP = ("send_message_to_user: Ask the learner to repeat 'I would like a "
              "cup of tea' aloud.")
DRILL = "Your turn! Please say this sentence aloud: 'I would like a cup of tea.'"
PERSON = 'msg_learner_turn'
DAEMON = 'daemon_goal_turn'


@pytest.fixture
def turn():
    """Set whose turn this is: the thread's request id, the one discriminator
    (dispatch.is_current_request_autonomous) the gate reads."""
    from hartos.threadlocal import thread_local_data
    previous = thread_local_data.get_request_id()
    yield thread_local_data.set_request_id
    thread_local_data.set_request_id(previous or '')


def _who(agent):
    """The chosen speaker's name, for a failure message."""
    return getattr(agent, 'name', agent)


def _verdict(status='completed', gate='yes'):
    verdict = {'status': status, 'action': DRILL_STEP, 'action_id': 1,
               'message': 'The learner was asked to repeat the sentence.',
               'evidence': {'message_index': 2, 'kind': 'tool_receipt'}}
    if gate is not None:
        verdict['can_perform_without_user_input'] = gate
    return verdict


def _the_step_asked(s, step, text, expects_reply, verdict):
    """``step`` dispatched, its one send ``text`` declared ``expects_reply``,
    then ``verdict``: the group log state_transition reads."""
    s.ledger.tasks['action_1'].description = step
    del s.group.messages[:]
    s.group.messages.append({'role': 'user', 'name': 'ChatInstructor',
                             'content': f'Execute Action 1: {step} ,Latest User message: '})
    s.group.messages += _send('drill1', text, expects_reply=expects_reply)
    s.group.messages.append({'role': 'user', 'name': 'StatusVerifier',
                             'content': json.dumps(verdict)})
    return s


def _owner(s, tmp_path, monkeypatch, step, text, expects_reply, verdict):
    """The completion owner's state for the step, its pending budget fresh."""
    s.lh.retry_tracker.reset_count(s.up, 1)
    state, result = _through_the_completion_owner(
        s, tmp_path, monkeypatch, step, [(text, expects_reply)], verdict)
    s.lh.retry_tracker.reset_count(s.up, 1)
    return state, result


# ── the fail-first: a drill send declared true, a completed + yes verdict ──

@pytest.mark.parametrize('gate', ['yes', None])
def test_a_drill_that_asked_is_held_on_the_persons_turn(selector, turn, gate):
    """RED at 424dcb26c: completed + yes went to the completion owner."""
    s = _the_step_asked(selector, DRILL_STEP, DRILL, True, _verdict(gate=gate))
    turn(PERSON)
    chosen = s.select(s.verify, s.group)
    assert chosen is None, (
        'the drill asked the learner and nobody answered, but the verdict '
        f'went on as if the step were done; got {_who(chosen)!r}')
    assert s.task._needs_user_input_action_id == 1, 'the step was not held for her'
    assert s.task._needs_user_input_kind == 'awaiting_reply', (
        'the step has asked already; the loop must say it waits for the reply')


def test_the_verdict_the_pipeline_acts_on_is_pending(selector):
    s = _the_step_asked(selector, DRILL_STEP, DRILL, True, _verdict())
    verdict = _verdict()
    before = json.dumps(verdict, sort_keys=True)
    settled = s.lh.verdict_the_tool_settles(s.up, 1, verdict)
    assert settled.get('status') == 'pending', (
        f'a completed verdict on a step whose ask is open was not held: {settled!r}')
    assert settled.get('action_id') == 1
    assert json.dumps(verdict, sort_keys=True) == before, "the judge's dict was changed"


def test_the_completion_owner_does_not_complete_the_drill(selector, tmp_path,
                                                          monkeypatch, turn):
    """RED at 424dcb26c: the verifier's yes made the asking send the receipt."""
    turn(PERSON)
    state, result = _owner(selector, tmp_path, monkeypatch, DRILL_STEP, DRILL,
                           True, {'status': 'completed',
                                  'can_perform_without_user_input': 'yes'})
    assert state == selector.lh.ActionState.PENDING, (state, result)


def test_on_a_daemon_turn_the_drill_retries_and_is_not_completed(
        selector, tmp_path, monkeypatch, turn):
    """Nobody can answer a daemon turn: the step goes back to the agent (the
    attempts bound then hands the goal to its person), and is never done."""
    turn(DAEMON)
    s = _the_step_asked(selector, DRILL_STEP, DRILL, True, _verdict())
    chosen = s.select(s.verify, s.group)
    assert chosen is s.assistant, _who(chosen)
    assert getattr(s.task, '_needs_user_input_action_id', None) is None
    state, result = _owner(selector, tmp_path, monkeypatch, DRILL_STEP, DRILL,
                           True, {'status': 'completed',
                                  'can_perform_without_user_input': 'yes'})
    assert state != selector.lh.ActionState.COMPLETED, (state, result)


# ── D4: Einstein's closing offer, by its own declaration ──

@pytest.mark.parametrize('declared, completes', [(False, True), (True, False)])
def test_einsteins_offer_completes_only_when_declared_false(
        selector, tmp_path, monkeypatch, turn, declared, completes):
    turn(PERSON)
    state, result = _owner(selector, tmp_path, monkeypatch, EINSTEIN_STEP,
                           EINSTEIN, declared,
                           {'status': 'completed',
                            'can_perform_without_user_input': 'yes'})
    assert (state == selector.lh.ActionState.COMPLETED) is completes, (
        f'expects_reply {declared}: {state} {result!r}')


@pytest.mark.parametrize('declared', [False, True])
def test_einsteins_verdict_goes_on_only_when_declared_false(selector, turn, declared):
    turn(PERSON)
    s = _the_step_asked(selector, EINSTEIN_STEP, EINSTEIN, declared, _verdict())
    chosen = s.select(s.verify, s.group)
    if declared:
        assert chosen is None and s.task._needs_user_input_action_id == 1, _who(chosen)
    else:
        assert chosen is s.chat_instructor, _who(chosen)
        assert getattr(s.task, '_needs_user_input_action_id', None) is None


# ── B1: a pending verdict holds at once when the step's ask is open ──

def test_a_pending_verdict_with_the_drill_out_holds_at_once(selector, turn):
    """RED at 424dcb26c: without a 'no' the pending step went back to the
    agent, which had nothing to do but ask again (English Coach, 11-29)."""
    turn(PERSON)
    s = _the_step_asked(selector, DRILL_STEP, DRILL, True,
                        _verdict(status='pending', gate=None))
    chosen = s.select(s.verify, s.group)
    assert chosen is None, _who(chosen)
    assert s.task._needs_user_input_action_id == 1


def test_a_pending_step_that_asked_nothing_goes_back_to_the_agent(selector, turn):
    """Owner 2026-11-04 kept: a step with no ask out is the agent's, now on
    every build.  RED at 424dcb26c on this interactive build only, where a
    'no' still stopped it; every production run is freed and already went
    back (design_part2 B1)."""
    turn(PERSON)
    s = _the_step_asked(selector, DRILL_STEP, 'Here is the sentence list.', False,
                        _verdict(status='pending', gate='no'))
    chosen = s.select(s.verify, s.group)
    assert chosen is s.assistant, _who(chosen)
    assert getattr(s.task, '_needs_user_input_action_id', None) is None


# ── a step that names another tool and asked: its ask holds it too ──
#
# rv_a3f3 F2 on a3f3acd2d: only a step naming no tool but the send was held,
# so "google_search ..., then send_message_to_user: ask ..." completed on its
# search with the parent's choice still open, while the parent commit
# (424dcb26c) held it on her turn when the verifier said 'no'.  The step's
# ask holds it now, whatever else its words name.  Once she answers, its
# search's receipt completes it; her answer alone does not, because the
# search is still owed (tools_owed_after_reply).

from types import SimpleNamespace  # noqa: E402

from tests.unit.test_completion_needs_real_work import _call, _result  # noqa: E402
from tests.unit.test_create_gate_stops_the_chat import _ledger_for  # noqa: E402

MIXED_STEP = ('google_search: find speech games for a two year old, then '
              'send_message_to_user: ask the parent which one to try')
CHOICE = ('Which game shall we try first: animal sounds, bubble words or '
          'peekaboo naming?')
ANSWER = 'Bubble words'
ASKED_IN = 'msg_ask1'          # the request _send('ask1', ...) went out in
ANSWERED_IN = 'msg_parent_answers'


def _mixed_window(searched=True, answered=False):
    """MIXED_STEP's group log: its dispatch, its search (when ``searched``),
    its send asking CHOICE declared expects_reply true, and the parent's
    ANSWER line (when ``answered``)."""
    log = [{'role': 'user', 'name': 'ChatInstructor',
            'content': f'Execute Action 1: {MIXED_STEP} ,Latest User message: '}]
    if searched:
        log += [_call('gs1', 'google_search', json.dumps({'query': 'speech games'})),
                _result('gs1', '1. Animal sounds game 2. Bubble words 3. Peekaboo naming')]
    log += _send('ask1', CHOICE, expects_reply=True)
    if answered:
        log.append({'role': 'user', 'name': 'UserProxy', 'content': ANSWER})
    return log


def _mixed_verdict(cited, gate=None):
    """The verifier's completed on MIXED_STEP, citing message ``cited``
    (rv_a3f3's probe P2 had 'no' as its retired field)."""
    verdict = {'status': 'completed', 'action': MIXED_STEP, 'action_id': 1,
               'message': 'Found games and asked the parent.',
               'evidence': {'message_index': cited, 'kind': 'tool_receipt'}}
    if gate is not None:
        verdict['can_perform_without_user_input'] = gate
    return verdict


def _mixed_owner(s, tmp_path, monkeypatch, window, cited, answered_in=None):
    """MIXED_STEP on a real ledger with ``window`` as its group log, and the
    verifier's completed citing ``cited`` handed to the completion owner
    from STATUS_VERIFICATION_REQUESTED.  ``answered_in``: the request whose
    turn brought the parent's ANSWER, recorded by the one writer
    (record_user_answer) against the ask recorded in ASKED_IN, as the create
    loop records it when the held step resumes.  Returns (state, result,
    the step's open ask afterwards, the reply receipt her answer makes)."""
    monkeypatch.setattr(s.lh.retry_tracker, 'pending_counts', {})
    with _ledger_for(s.up, tmp_path, in_progress=True) as led:
        led.tasks['action_1'].description = MIXED_STEP
        monkeypatch.setattr(s.lh, 'get_registered_ledger', lambda _up: led)
        s.group.messages[:] = window
        if answered_in:
            assert s.lh.record_ask_delivered(s.up, 1, ASKED_IN, None, 0,
                                             via='send', question=CHOICE)
            assert s.lh.record_user_answer(s.up, 1, ANSWER, 0,
                                           request_id=answered_in)
        reply = s.lh.recorded_reply_evidence(s.up, 1, s.group, 0)
        s.lh.force_state_through_valid_path(
            s.up, 1, s.lh.ActionState.STATUS_VERIFICATION_REQUESTED, 'test')
        result = s.lh.lifecycle_hook_process_verifier_response(
            s.up, _mixed_verdict(cited), SimpleNamespace(current_action=1), flow=0)
        return (s.lh.get_action_state(s.up, 1), result,
                s.lh.step_open_ask(s.up, 1), reply)


@pytest.mark.parametrize('gate', ['no', None])
def test_a_step_naming_another_tool_that_asked_is_held_on_the_persons_turn(
        selector, turn, gate):
    """RED at a3f3acd2d (rv_a3f3 probe P2): the verdict went on to the
    completion owner with the parent's choice still open."""
    s = selector
    s.ledger.tasks['action_1'].description = MIXED_STEP
    s.group.messages[:] = _mixed_window()
    verdict = _mixed_verdict(cited=2, gate=gate)
    turn(ASKED_IN)
    settled = s.lh.verdict_the_tool_settles(s.up, 1, dict(verdict))
    assert settled.get('status') == 'pending', (
        f"the step's ask is open but its completed verdict stood: {settled!r}")
    s.group.messages.append({'role': 'user', 'name': 'StatusVerifier',
                             'content': json.dumps(verdict)})
    chosen = s.select(s.verify, s.group)
    assert chosen is None, (
        'the step asked the parent and nobody answered, but the verdict went '
        f'on as if it were done; got {_who(chosen)!r}')
    assert s.task._needs_user_input_action_id == 1, 'the step was not held for her'
    assert s.lh.step_open_question(s.up, 1) is not None


def test_the_completion_owner_does_not_complete_a_step_naming_another_tool_that_asked(
        selector, turn, tmp_path, monkeypatch):
    """RED at a3f3acd2d (rv_a3f3 probe P2): COMPLETED on its search's
    receipt, the parent's choice still open."""
    turn(ASKED_IN)
    state, result, still_open, _reply = _mixed_owner(
        selector, tmp_path, monkeypatch, _mixed_window(), cited=2)
    assert state == selector.lh.ActionState.PENDING, (state, result)
    assert still_open is not None and still_open[1] == CHOICE, still_open


@pytest.mark.parametrize('searched', [True, False])
def test_once_answered_a_step_naming_another_tool_still_needs_that_tools_receipt(
        selector, turn, tmp_path, monkeypatch, searched):
    """After her answer the ask no longer holds the step, and the verdict
    cites the asking send, which is no receipt.  With the search's result in
    the step's window the step completes on it: the search that led to the
    question is not owed again, as REUSE keeps the calls made before the ask
    (calls_before_ask).  Without it her answer stands as the reply receipt,
    yet the step is not done: google_search is still owed
    (tools_owed_after_reply)."""
    turn(ANSWERED_IN)
    window = _mixed_window(searched=searched, answered=True)
    asking_send = len(window) - 2
    state, result, still_open, reply = _mixed_owner(
        selector, tmp_path, monkeypatch, window, cited=asking_send,
        answered_in=ANSWERED_IN)
    assert still_open is None, f'her recorded answer left the ask open: {still_open!r}'
    completed = selector.lh.ActionState.COMPLETED
    if searched:
        assert state == completed, (state, result)
    else:
        assert reply is not None and reply.get('reply') == ANSWER, reply
        assert state != completed, (
            f'her answer alone completed a step whose search never ran: {result!r}')


# ── the real create loop: waiting never wears the step out ──
#
# hartos-84's question on this change: a completed verdict on a step whose
# ask is open now counts as pending, and the pending budget
# (lifecycle_hooks.retry_tracker, 3 per action, reset only when the step
# completes, gives up or errors) ends a step "Action failed after 3 retry
# attempts".  Can a step that is rightly waiting for its person run it out?

from tests.conftest import idle_desktop  # noqa: E402,F401  (create_env's fixture)
from tests.unit.test_create_loop_end_to_end import (  # noqa: E402,F401
    UP, _action_file, create_env)
from tests.unit.test_an_approved_plan_runs_autonomously import (  # noqa: E402
    _finish_approved_plan, _owner_asks)

QUESTION = 'Which three sources should I use for the summary?'
WORN_OUT = ('error', 'gave_up', 'completed', 'terminated')


def _verdicts(env):
    return sum(1 for m in env.script.gc.messages
               if isinstance(m, dict) and m.get('name') == 'StatusVerifier'
               and '"status"' in str(m.get('content') or ''))


def _step_1_asks(env, status, monkeypatch):
    """Action 1's helper sends QUESTION declared expects_reply true; the
    verifier answers ``status`` for it ('pending' is the verdict HEAD
    already held this way).  The pending budget starts at zero: it is
    process-wide and create_env does not reset it (ActionRetryTracker has
    no clear())."""
    monkeypatch.setattr(env.lh.retry_tracker, 'pending_counts', {})
    env.script.tools = {1: ('send_message_to_user',
                            {'text': QUESTION, 'expects_reply': True})}
    if status == 'pending':
        env.script.pending_ids = {1}


@pytest.mark.parametrize('status', ['completed', 'pending'])
def test_a_held_step_outlasts_turns_with_no_answer(create_env, monkeypatch, status):
    """The person's turn: action 1 asks and is held.  Then three turns that
    bring no answer: the asking request twice more (the 10-19 web retry
    storm re-posts a request id) and a build resuming on its saved input on
    her turn (text_is_the_persons False).  After each, the step is still
    held for her: never failed, given up or done, and not banked."""
    env = create_env
    _step_1_asks(env, status, monkeypatch)
    for n, (request, persons) in enumerate(
            [('request-1', True), ('request-1', True), ('request-1', True),
             ('request-2', False)], 1):
        reply = _finish_approved_plan(env, request, turns=1,
                                      text_is_the_persons=persons)
        state = env.lh.get_action_state(UP, 1).value
        assert state not in WORN_OUT, (
            f'turn {n}: the waiting step became {state!r} after '
            f'{_verdicts(env)} verdict(s); reply {reply!r}')
        assert getattr(env.cr.user_tasks[UP], '_needs_user_input_action_id',
                       None) == 1, f'turn {n}: no longer held; reply {reply!r}'
        assert _action_file(env, 1) is None, f'turn {n}: the unanswered step was banked'


@pytest.mark.parametrize('status', ['completed', 'pending'])
def test_on_a_daemon_turn_a_step_that_asked_is_handed_on_not_failed(
        create_env, monkeypatch, status):
    """Nobody can answer a daemon turn, so the agent re-runs the step and the
    verifier judges it again; the attempts bound then hands the goal to its
    person (_ask_for_help, as test_create_loop_end_to_end's stuck action).
    The step is never failed, given up or done, and not banked."""
    env = create_env
    _step_1_asks(env, status, monkeypatch)
    asks = _owner_asks(monkeypatch)
    reply = _finish_approved_plan(env, 'daemon_e2e_create', turns=1)
    state = env.lh.get_action_state(UP, 1).value
    assert state not in WORN_OUT, (
        f'the step became {state!r} after {_verdicts(env)} verdict(s); reply {reply!r}')
    assert _action_file(env, 1) is None, 'the unanswered step was banked'
    assert [e.get('action_id') for e in asks] == [1], (asks, reply, _verdicts(env))
