"""#436: a REUSE step whose words name only the send, and whose Assistant
wrote its answer instead of sending it, gives the person that answer as the
turn's reply and waits for their reply.  No re-steer rewrites it.

LIVE 2026-12-14 21:46 IST, installed build #51, Einstein agent 1796072370280.
Its one step is "send_message_to_user: Send a warm, friendly response in plain
English ...", request msg_1797264973730_run3.  The model wrote a 232-word
answer and called no tool (llm_outbound row 2), so the person saw it only as
a Thinking bubble.  The verifier said completed and the gate refused it
("[FABRICATED-COMPLETE] ... ['send_message_to_user'] produced no real
result", gui_app.log:5541).  It re-steered, and about 10 s and two model
calls later the model sent a different text.  The owner: "over thinking when
answer was already available".

The fix adds the missing branch between two halves that already exist
(design D:/HART/lanes/reviews/hartos-c9/f436/design.md, review rv_f436d
GO-WITH-CHANGES):
  * reuse_recipe._reuse_ask_only_step(returned_text=...) and
    _reuse_ask_index.  A written answer the turn returns, for a step whose
    words name the send, is a delivery that declares nothing.  So it is an
    ask (#161 High 3; owner 12-02, D3), recorded via 'reply';
  * reuse_recipe._reuse_synthesis_turn's held branch.  The reply to a held
    step whose ask went out this turn is its question, with no model call.

Each bound below is pinned as "refused as today":
  * the send is the only tool owed and the only tool the words name;
  * it is a person's own turn, by the turn's own id;
  * it is the last step of its flow (design R2: a written check in the
    middle of a flow would go to the person);
  * the written answer is the Assistant's: the walker AND is_written_answer,
    the receipt finder's pair.  rv_f436d change 1: the walker alone returned
    a 'User'-seat tool output on the 20:47:58 turn.

Driven through the real chat_agent, gate, ledger and autogen group chat, with
the model seats scripted (the speech fixture of
tests/unit/test_reuse_reply_is_evidence.py).

    python -m pytest tests/unit/test_a_written_answer_to_a_send_step_is_the_reply.py -q
"""
import json
import os
import sys

import pytest

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tests.unit.test_reuse_reply_is_evidence import (  # noqa: E402,F401  (fixture)
    _completed, _task, speech)

# The live step's words, verbatim; its recipe banks the send, as Einstein's.
_STEP = ('send_message_to_user: Send a warm, friendly response in plain '
         'English, incorporating exactly one simple everyday example or '
         'thought experiment to explain the concept.')
# A written answer with no question in it, so no reader takes it for an ask
# by its words: the daemon hand-off reads a written question.
_ANSWER = ("Hey there! The sky looks blue because sunlight carries every "
           "colour, and the tiny bits of air scatter the short blue waves far "
           "more than the long red ones. Think of throwing marbles and "
           "ping-pong balls at a fence: the light balls bounce off in every "
           "direction, just as blue light bounces all over the sky. That is "
           "why the whole sky glows blue on a clear day.")
# Longer than the 1000 characters an ask record keeps
# (lifecycle_hooks.record_ask_delivered).
_LONG_ANSWER = ' '.join([_ANSWER] + [
    f"Part {n}: at sunset the light crosses much more air, so most of the "
    f"blue is scattered away before it reaches you and the reds are left."
    for n in range(1, 10)])
# What the re-steered model sent instead at 21:46:32.
_SENT_INSTEAD = "That's a great question! Think about it like this."
_READ = {'content': '', 'tool_calls': [{
    'id': 'read_1', 'type': 'function',
    'function': {'name': 'read_item', 'arguments': json.dumps({'item': 2})}}]}


def _flow(*more, step=_STEP):
    """The Einstein flow: one step that names only the send, banked with it."""
    return [{'action': step, 'action_id': 1, 'can_perform_without_user_input': 'yes',
             'recipe': [{'steps': 'answer the learner',
                         'tool_name': 'send_message_to_user'}]},
            *more]


_GOODBYE = {'action': 'say goodbye to the learner', 'action_id': 2,
            'can_perform_without_user_input': 'yes', 'recipe': []}


def _writes(first, send_step=1, resend=True):
    """The live model on the send step: its first answer is ``first`` (text,
    a message dict, or a callable of the state).  Steered again, it calls
    the send with other words and expects_reply true, as the 21:46:32
    re-steer did (``resend``); otherwise it writes ``first`` again.  On the
    person's reply turn it judges the reply and asks nothing."""
    def script(state, aid, content):
        state['assistant_calls'].append((state['turn'], aid))
        if aid != send_step:
            return 'The sky is a lovely thing to wonder about.'
        if state['turn'] == 'reply':
            return 'Glad that helped.'
        n = state['assistant_calls'].count((state['turn'], aid))
        if n == 1 or not resend:
            return first(state) if callable(first) else first
        if not state['sends']:
            return {'content': '', 'tool_calls': [{
                'id': f'send_{n}', 'type': 'function',
                'function': {'name': 'send_message_to_user',
                             'arguments': json.dumps({'text': _SENT_INSTEAD,
                                                      'expects_reply': True})}}]}
        return 'Waiting for the learner.'
    return script


def _verdicts(state, aid, content):
    state['verdicts'].append((state['turn'], aid))
    return _completed(state, aid, content)


def _run(speech, actions=None, first=_ANSWER, send_step=1, resend=True):
    run = speech(actions=actions or _flow(), verdict_script=_verdicts,
                 assistant_script=_writes(first, send_step, resend))
    run.state.update(assistant_calls=[], verdicts=[])
    return run


def _resteered(run, aid=1):
    """The gate refused the step and posted a re-steer (its one counter)."""
    return run.rr._reuse_resteer_counts.get((run.key, aid), 0) >= 1


# ── the live shape ───────────────────────────────────────────────────────

def test_the_written_answer_is_not_steered_again(speech):
    """One model call and one verdict for the step; no re-steer, no send,
    and nothing sent to the person outside the turn's reply."""
    run = _run(speech)
    run.turn('Why is the sky blue', 'request-1')
    assert not _resteered(run), 'the gate re-steered a step whose answer was written'
    assert (run.key, 1) not in run.rr._reuse_fab_pending
    assert [a for _t, a in run.state['assistant_calls'] if a == 1] == [1]
    assert [a for _t, a in run.state['verdicts'] if a == 1] == [1]
    assert run.state['sends'] == []
    run.rr.send_message_to_user1.assert_not_called()


def test_the_step_waits_for_the_reply_with_the_answer_as_its_ask(speech):
    """The written answer is the step's delivery, which declares nothing, so
    the step holds through the canonical wait with the ask recorded via
    'reply' under this turn's request."""
    from agent_ledger.core import TaskStatus
    run = _run(speech)
    run.turn('Why is the sky blue', 'request-1')
    assert _task(run, 1).status == TaskStatus.BLOCKED, _task(run, 1).status
    assert _task(run, 1).blocked_reason == 'input_required'
    ask = run.L.ledger_open_ask(run.key, 1, 0) or {}
    assert ask.get('via') == 'reply', ask
    assert ask.get('question') == _ANSWER
    assert ask.get('request_id') == 'request-1'
    assert run.rr.user_tasks[run.key].current_action == 1


@pytest.mark.parametrize('answer', [_ANSWER, _LONG_ANSWER],
                         ids=['short', 'longer_than_the_ask_record'])
def test_the_person_gets_the_whole_written_answer_once(speech, answer):
    """The turn's reply is the answer the model wrote, whole, even past the
    1000 characters the ask record keeps; it reaches the person once."""
    assert len(_LONG_ANSWER) > 1000
    run = _run(speech, first=answer)
    reply = run.turn('Why is the sky blue', 'request-1')
    assert reply == answer, reply
    assert run.state['sends'] == []
    run.rr.send_message_to_user1.assert_not_called()


def test_the_persons_next_message_completes_the_step(speech):
    """The reply stands in for the send (#161, 'reply' reached the person):
    the person's next message completes the step with their words as its
    evidence, and nobody is asked again."""
    from agent_ledger.core import TaskStatus
    run = _run(speech)
    run.turn('Why is the sky blue', 'request-1')
    assert (run.L.ledger_open_ask(run.key, 1, 0) or {}).get('via') == 'reply'
    run.turn('oh, like the ping-pong balls, thanks', 'request-2', kind='reply')
    assert _task(run, 1).status in (TaskStatus.COMPLETED, TaskStatus.TERMINATED), \
        _task(run, 1).status
    answers = _task(run, 1).context.get(run.L.USER_INPUT_EVIDENCE_KEY) or []
    assert answers and answers[-1]['answer'] == 'oh, like the ping-pong balls, thanks'
    assert run.state['sends'] == []


# A third question's answer, distinct from the first, so the reply is
# provably this turn's.
_SALT = ("The sea is salty because rivers carry tiny bits of rock salt into "
         "it, and the sun lifts the water away while the salt stays behind.")


def _incomplete_steers(run, since):
    """The synthesis's "not every action was done" steers posted after
    steer number ``since``."""
    head = run.rr._REUSE_SYNTHESIS_STEER_INCOMPLETE.split('{unrun}')[0]
    return [s for s in run.state['steers'][since:] if s.startswith(head)]


def test_a_warm_session_gives_the_third_question_its_written_answer(speech):
    """rv_f436 F1.  The flow runs again in a warm session: turn 1 asks,
    turn 2's reply finishes the run, turn 3 is a new question whose step
    writes its answer.  The step's ledger task still reads COMPLETED from
    the run before, so the wait is taken on ActionState only and the
    ledger's BLOCKED reader (_reuse_held_action) cannot see it
    (lifecycle_hooks.mark_action_waiting_for_user's known limit).  The
    person must still get the written answer, not the "not every action
    was done" report, and their next message closes the step."""
    from agent_ledger.core import TaskStatus
    run = _run(speech, first=lambda s: _SALT if s['turn'] == 'third' else _ANSWER,
               resend=False)
    run.turn('Why is the sky blue', 'request-1')
    run.turn('Thanks!', 'request-2', kind='reply')
    since = len(run.state['steers'])
    reply = run.turn('And why is the sea salty?', 'request-3', kind='third')
    # The shape this test exists for: a stale ledger copy, a hold the
    # ledger reader cannot see, the 'reply' ask under this turn.
    assert _task(run, 1).status == TaskStatus.COMPLETED, _task(run, 1).status
    assert run.rr._reuse_held_action(run.key) is None
    ask = run.L.ledger_open_ask(run.key, 1, 0) or {}
    assert (ask.get('via'), ask.get('request_id')) == ('reply', 'request-3'), ask
    assert reply == _SALT, reply
    assert _incomplete_steers(run, since) == []
    assert run.state['sends'] == []
    run.turn('Got it, thank you', 'request-4', kind='reply')
    answers = _task(run, 1).context.get(run.L.USER_INPUT_EVIDENCE_KEY) or []
    assert answers and answers[-1]['answer'] == 'Got it, thank you', answers
    assert run.L.ledger_open_ask(run.key, 1, 0) is None


def test_a_warm_session_third_question_sent_replies_with_the_send(speech):
    """On the same stale ledger copy a step that SENDS its question is held
    like a fresh one (rv_e70a F1): the held branch replies with the send
    that asked, so the person gets the sent words once, as the reply.  This
    turn ends on a verdict; the narration tail after a send is pinned in
    test_a_held_step_replies_with_its_question.py."""
    sent = _SALT + ' Want another?'

    def first(state):
        if state['turn'] != 'third':
            return _ANSWER
        if state['sends']:
            return 'Waiting for the learner.'
        return {'content': '', 'tool_calls': [{
            'id': 'send_third', 'type': 'function',
            'function': {'name': 'send_message_to_user',
                         'arguments': json.dumps({'text': sent,
                                                  'expects_reply': True})}}]}
    run = _run(speech, first=first, resend=False)
    run.turn('Why is the sky blue', 'request-1')
    run.turn('Thanks!', 'request-2', kind='reply')
    since = len(run.state['steers'])
    reply = run.turn('And why is the sea salty?', 'request-3', kind='third')
    ask = run.L.ledger_open_ask(run.key, 1, 0) or {}
    assert (ask.get('via'), ask.get('request_id')) == ('send', 'request-3'), ask
    assert reply == sent, reply
    assert run.state['sends'] == [sent]
    assert _incomplete_steers(run, since) == []


def test_another_arrival_on_the_session_does_not_take_the_reply(speech):
    """rv_f436 F2 (its probe P9).  Another arrival rewrites the session's
    latest request id while the person's turn runs (a daemon tick landing
    on a person's session is a documented live case).  The ask was recorded
    under the turn's own id, so the reply is matched against that id, not
    the session's latest, and the person still gets the written answer."""
    holder = {}

    def verdicts(state, aid, content):
        holder['run'].rr.request_id_list[holder['run'].key] = 'request-other'
        return _verdicts(state, aid, content)
    run = holder['run'] = speech(actions=_flow(), verdict_script=verdicts,
                                 assistant_script=_writes(_ANSWER, resend=False))
    run.state.update(assistant_calls=[], verdicts=[])
    reply = run.turn('Why is the sky blue', 'request-1')
    ask = run.L.ledger_open_ask(run.key, 1, 0) or {}
    assert (ask.get('via'), ask.get('request_id')) == ('reply', 'request-1'), ask
    assert reply == _ANSWER, reply
    assert _incomplete_steers(run, 0) == []


# ── refused and re-steered as today ──────────────────────────────────────

def test_a_control_json_is_not_a_written_answer(speech):
    run = _run(speech, first=json.dumps({'status': 'completed', 'action_id': 1}))
    run.turn('Why is the sky blue', 'request-1')
    assert _resteered(run)


def test_a_step_naming_another_tool_beside_the_send_is_steered(speech):
    step = 'send_message_to_user: tell the learner what read_item gives for item 2'
    run = _run(speech, actions=_flow(step=step))
    run.turn('Why is the sky blue', 'request-1')
    assert _resteered(run)


def test_a_daemon_turn_is_steered(speech):
    run = _run(speech, resend=False)
    run.turn('Why is the sky blue', 'daemon_goal436')
    assert _resteered(run)


def test_a_step_that_wrote_nothing_is_steered(speech):
    run = _run(speech, first=_READ)
    run.turn('Why is the sky blue', 'request-1')
    assert _resteered(run)


def test_an_answer_written_for_an_earlier_step_is_not_this_steps(speech):
    """Step 1 names no tool and writes its answer; step 2, the last, names
    only the send and writes nothing.  Step 1's words are before step 2's
    dispatch, so they are not step 2's delivery."""
    first = {'action': 'Write one sentence about the sky for the learner.',
             'action_id': 1, 'can_perform_without_user_input': 'yes', 'recipe': []}
    last = dict(_flow()[0], action_id=2)
    send_step = _writes(_READ, send_step=2)

    def script(state, aid, content):
        if aid == 1:
            state['assistant_calls'].append((state['turn'], aid))
            return _ANSWER
        return send_step(state, aid, content)
    run = speech(actions=[first, last], verdict_script=_verdicts,
                 assistant_script=script)
    run.state.update(assistant_calls=[], verdicts=[])
    run.turn('Why is the sky blue', 'request-1')
    assert run.rr.user_tasks[run.key].current_action == 2, \
        'step 1 did not complete on its written answer'
    assert _resteered(run, aid=2)


def test_the_same_step_in_the_middle_of_a_flow_is_steered(speech):
    """Design R2: only the last step of its flow.  A written line on an
    earlier step ("Yes, it has the ball sounds") must not reach the person
    as the reply and hold the turn."""
    run = _run(speech, actions=_flow(_GOODBYE))
    run.turn('Why is the sky blue', 'request-1')
    assert _resteered(run)


def test_a_tool_output_from_another_seat_is_not_the_written_answer(speech):
    """rv_f436d 3a, the 20:47:58 shape: no Assistant prose after the
    dispatch, and a 'User'-seat line that carries a tool's output.  The
    walker alone returns that line; is_written_answer refuses it.  The step
    is re-steered and the person never gets that line as the reply."""
    tool_output = 'Item 2: observed value 20'
    holder = {}

    def first(state):
        holder['run'].gc.messages.append(
            {'role': 'user', 'name': 'User', 'content': tool_output})
        return _READ
    run = holder['run'] = _run(speech, first=first)
    reply = run.turn('Why is the sky blue', 'request-1')
    assert _resteered(run)
    assert reply != tool_output


def test_an_empty_turn_id_is_steered_whatever_the_session_holds(speech):
    """rv_f436d 3b: the turn's own id is empty (a run that lost its id)
    while a person's request lands on the session meanwhile.  The gate reads
    the turn's own id, so this is nobody's turn and the step is re-steered;
    the hold helper's fallback to the session's latest id does not decide
    it."""
    from hartos.threadlocal import thread_local_data
    holder = {}

    def first(state):
        holder['run'].rr.request_id_list[holder['run'].key] = 'request-person'
        return _ANSWER
    run = holder['run'] = _run(speech, first=first, resend=False)
    previous = thread_local_data.get_request_id()
    thread_local_data.set_request_id('')
    try:
        run.turn('Why is the sky blue', '')
    finally:
        thread_local_data.set_request_id(previous)
    assert _resteered(run)
