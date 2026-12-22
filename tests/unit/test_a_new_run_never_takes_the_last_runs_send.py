"""A new run's step is never credited with the run before it's work.

LIVE 2026-12-15 14:44-14:48 IST, the owner's one-step agent 361 on the
installed build #52 (HARTOS 628920369); markers, times and ids only:

  14:44:57  rid by9dl2: action 1 completed, the pointer advanced to 2 and
            [FAB-GUARD] stamped the watermark "for action 2: 96 pre-existing".
  14:45:33  the same turn's synthesis round SENT: a call id newer than the
            watermark.
  14:45:48  rid x6p5dv (a message kept while by9dl2 ran):
            [RUN-BOUNDARY] "pointer 2 is past the end of 1 action(s) - reset
            to action 1", and no watermark stamp after it.
  14:46:2x  action 1 called get_user_id only; the StatusVerifier said
            'completed'; [FAB-GUARD] executed=[..., send_message_to_user],
            unrun=[]: by9dl2's send counted as this run's.
  14:46:34  [REUSE-VERIFY] found no receipt in the step's own window ->
            GAVE_UP, a steered synthesis, a second synthesis round; the turn
            took 2 min 19 s.

WHY.  The fabrication gate (reuse_recipe._reuse_fabricated_tools) and
ToolMessageHandler's phantom check read the session's watermark
(Action.evidence_seen_call_ids): the call ids already present when the
current action was dispatched.  Only the advance (_advance_reuse_action)
stamped it.  The run boundary rewinds current_action to 1
(lifecycle_hooks._reset_finished_pointer, from chat_agent's
clear_action_states) and stamped nothing, so the new run's action 1 kept
the previous run's last watermark and took any call made after it as its
own.

THE RULE.  A rewind starts a new run, and a new run starts a new window:
when the run boundary rewinds, the watermark is stamped again, through the
one stamp (_reuse_start_run).  A turn that continues a run keeps its window.

Driven through the warm REUSE session of tests/unit/test_reuse_reply_is_evidence.py
(`speech`).  Real: chat_agent, its run boundary, its replay loop
(get_agent_response), the gate, the re-steer, the state machine and the
ledger, over an autogen group chat.  Stand-ins (the fixture's): the session
itself, built in place of create_agents_for_user; the group's speaker
selection; the two tools (send_message_to_user with the real signature and
success reply, read_item); the scripted Assistant and StatusVerifier seats;
and Mocks for create_schedule, send_message_to_user1,
charge_goal_work_completed and get_role.  The tests assert what the person
receives (the sends).

    python -m pytest tests/unit/test_a_new_run_never_takes_the_last_runs_send.py -q
"""
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tests.unit.test_completion_needs_real_work import _call, _result  # noqa: E402
from tests.unit.test_reuse_reply_is_evidence import ASK_LINE, speech  # noqa: E402,F401

SEND, READ = 'send_message_to_user', 'read_item'
#: One step that reads, then tells the person: the shape of agent 361's step
#: (get_user_id, then send_message_to_user), with the fixture's read tool.
STEP = [{'action': 'read_item 1, then send_message_to_user: tell the person the value',
         'action_id': 1, 'can_perform_without_user_input': 'yes', 'recipe': []}]
FIRST, SECOND = 'Item 1 is 10.', 'Item 1 is still 10.'


def _calls(*calls):
    """One Assistant message carrying the given (call id, tool, args) calls."""
    return {'content': '', 'tool_calls': [
        _call(cid, name, json.dumps(args))['tool_calls'][0] for cid, name, args in calls]}


def _read(turn):
    return (f'read_{turn}', READ, {'item': 1})


def _send(turn, text):
    return (f'send_{turn}', SEND, {'text': text, 'expects_reply': False})


def _model(plans, obeys_send_steer=True):
    """Step 1's Assistant: on each turn's dispatch it makes that turn's planned
    calls (``plans[turn]``) once; to a re-steer owing the send it sends
    (``SECOND``) when ``obeys_send_steer``; anything else gets a line of text."""
    def script(state, aid, content):
        from hartos import reuse_recipe as rr
        if aid != 1:
            return None
        turn = state['turn']
        owes_send = rr._REUSE_NOT_COMPLETE_MARKER in content and SEND in content
        if owes_send and obeys_send_steer:
            return _calls(_send(f'{turn}_steered', SECOND))
        done = state.setdefault('planned', set())
        if turn not in done and content.startswith(rr._REUSE_ACTION_MESSAGE_PREFIX):
            done.add(turn)
            return _calls(*plans[turn])
        return 'Done.'
    return script


def _completed(state, aid, content):
    return json.dumps({'status': 'completed', 'action_id': aid})


def test_the_previous_runs_late_send_is_not_the_new_runs_send(speech):
    """The live shape: a one-step run finished (pointer past the end), then
    a send landed after the advance stamped the window (by9dl2's synthesis
    round).  The next turn's run starts over; its step 1 reads and sends
    nothing on its own, so the gate owes the send and the person gets it."""
    run = speech(actions=STEP, verdict_script=_completed, assistant_script=_model({
        'first': [_read('first'), _send('first', FIRST)],
        'again': [_read('again')]}))
    run.turn('what is item 1?', 'request-1', kind='first')
    assert run.state['sends'] == [FIRST], run.state['sends']
    assert run.rr.user_tasks[run.key].current_action == 2, 'the one step finished'
    run.gc.messages.extend([_call('late_send', SEND, json.dumps({'text': 'Anything else?'})),
                            _result('late_send', 'Message sent successfully to user '
                                                 'with request_id: request-1')])

    run.turn('and now?', 'request-2', kind='again')

    assert run.state['sends'] == [FIRST, SECOND], (
        "the new run's step 1 was credited with the previous run's send: "
        f'{run.state["sends"]}')
    assert run.L.get_action_state(run.key, 1) != run.L.ActionState.GAVE_UP


def test_a_run_that_ended_on_a_given_up_step_starts_a_new_window(speech):
    """The other rewind: the final step GAVE_UP, so the pointer stays on 1
    and only the run's start moves (live 14:48:39, rid gx1v27: "final
    action 1/1 is gave_up").  Turn 1 sent but never read, and gave up after
    its re-steers; its send is that run's, not the next run's."""
    run = speech(actions=STEP, verdict_script=_completed, assistant_script=_model({
        'first': [_send('first', FIRST)],
        'again': [_read('again')]}))
    run.turn('what is item 1?', 'request-1', kind='first')
    assert run.state['sends'] == [FIRST] and run.state['read'] == []
    assert run.L.get_action_state(run.key, 1) == run.L.ActionState.GAVE_UP, (
        'precondition: the first run gave up on its unrun read')

    run.turn('try again', 'request-2', kind='again')

    assert run.state['read'] == [1]
    assert run.state['sends'] == [FIRST, SECOND], (
        "the new run's step 1 was credited with the given-up run's send: "
        f'{run.state["sends"]}')
    assert run.L.get_action_state(run.key, 1) != run.L.ActionState.GAVE_UP


def test_a_turn_that_continues_the_run_keeps_its_window(speech):
    """No rewind, no new window: step 1 of three asked and holds for the
    person; a goal tick then runs the boundary (chat_agent runs it before
    the held-step gate) and answers that the step waits.  A call made in
    between stays outside the step's window, and nobody is asked twice."""
    from core.agent_tools import is_waiting_for_person
    run = speech(ask_verdict='pending')
    run.turn('hi, I am ready', 'request-1')
    assert run.state['sends'] == [ASK_LINE]
    window = set(run.rr.user_tasks[run.key].evidence_seen_call_ids)
    run.gc.messages.extend([_call('between', READ, json.dumps({'item': 2})),
                            _result('between', 'Item 2: observed value 20')])

    reply = run.turn('tick', 'daemon_goal_turn', kind='reply')

    assert is_waiting_for_person(reply), reply
    assert run.state['sends'] == [ASK_LINE], 'the person was asked again'
    assert run.rr.user_tasks[run.key].current_action == 1
    assert run.rr.user_tasks[run.key].evidence_seen_call_ids == window, (
        'a turn that continues the run re-stamped its window')
