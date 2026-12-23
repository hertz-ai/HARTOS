"""The same reply does not close one sub-step after another.

Live 22 Dec 2026, 23:26:27-23:28:14 IST (agent 361, a typed turn): the
verifier split a saved step into sub-steps, and the walk steered them one by
one.  The Assistant answered each steer with the reply it had already
written, word for word and with no tool call between, and each verdict closed
one more sub-step.  The turn took 17 model calls and about 107 s; the person
got the reply that was ready about 37 s earlier.

NOW: when the reply a verdict judged is exactly the reply that closed the
sub-step before it, and no tool call was added between the two, the rest are
SKIPPED in the ledger and the step goes to the one completion gate
(_advance_reuse_action), which returns the written answer, makes the model
run a tool the step still owes, or advances.  A part left that names
a tool of its own is steered: the gate reads only the step's words.

Real group, real selector, real SmartLedger, real gate, through
rr.chat_agent; the model server is a fake HTTP transport.

    python -m pytest tests/unit/test_the_same_reply_ends_the_substeps.py -q
"""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

pytest.importorskip('autogen', reason='autogen not installed')
pytest.importorskip('httpx')

from agent_ledger.core import TaskStatus  # noqa: E402
from hartos.lifecycle_hooks import person_waits_on  # noqa: E402
from tests.unit.loading_engine import turn  # noqa: E402
from tests.unit.test_create_loop_end_to_end import create_env  # noqa: E402,F401
from tests.unit.test_a_steered_helper_is_made_to_call_the_tool_it_owes import (  # noqa: E402,F401
    STEP_PROSE, STEP_SEND, _client_code, h, steer_texts)
from tests.unit.test_the_agent_may_stay_silent_on_speech_not_for_it import (  # noqa: E402,F401
    _a_clean_thread, real)

READ, SAVE = 'get_data_by_key', 'save_data_in_memory'
STEP_SAVE = "save_data_in_memory: save the person's home city under the key home_city"
REPLY = ('Today in Chennai it is 31 degrees and humid. Rain is likely after '
         '4 pm, so carry an umbrella.')
SUBS = ['look at the temperature', 'look at the rain', 'look at the wind',
        'put the summary together']


@pytest.fixture
def split(real):
    """A one-step flow whose verifier splits the step on its first verdict
    and says 'completed' on every later one."""
    h_, rr = real.h, real.rr

    def build(step, parts=SUBS):
        real.build(step)                       # the per-session stores of a turn
        s = h_.build(step_text=step, next_step=None)
        completed = h_.verdict()
        seen = {'n': 0}

        def verifier(body, n):
            seen['n'] += 1
            if seen['n'] == 1:
                return {'content': json.dumps({
                    'status': 'requires_breakdown', 'action_id': 1,
                    'message': 'too much for one go',
                    'subtasks': [{'subtask_id': f'1.{i}', 'description': d}
                                 for i, d in enumerate(parts, 1)]})}
            return completed(body)
        h_.wire.answers['StatusVerifier'] = verifier
        return s

    def say(s, words='What is the weather like?', **kw):
        return real.say(s, words, open_mic=False, **kw)

    def steered(r):
        return [str(m.get('content'))[len(rr._REUSE_SUBTASK_STEER_PREFIX):]
                for m in r.messages if isinstance(m, dict)
                and str(m.get('content') or '').startswith(rr._REUSE_SUBTASK_STEER_PREFIX)]

    def statuses(s):
        tasks = rr.user_ledgers[s.up].tasks
        return [tasks[f'1.{i}'].status for i in range(1, len(SUBS) + 1)]

    real.build_split, real.ask, real.steered, real.statuses = build, say, steered, statuses
    return real


def test_the_live_case_returns_the_reply_and_steers_no_third_substep(split):
    """The step names only the send and the Assistant wrote its answer: the
    gate's written-answer rule takes it, so the parent must be free to wait.
    RED before: every sub-step was steered."""
    s = split.build_split(STEP_SEND)
    split.h.wire.answers['Assistant'] = lambda body, n: {'content': REPLY}
    r = split.ask(s)
    assert split.steered(r) == SUBS[:2], split.steered(r)
    assert r.reply == REPLY, repr(r.reply)
    assert split.statuses(s) == [TaskStatus.COMPLETED] * 2 + [TaskStatus.SKIPPED] * 2
    assert person_waits_on(s.up, 1, split.rr._reuse_action_flow(s.up, 1)), (
        'the step could not take the wait for the person')

    # The next turn finds no sub-step left over from this one.
    split.h.wire.answers['Assistant'] = lambda body, n: {'content': 'You are welcome.'}
    r2 = split.ask(s, 'Thank you', request_id='rq-substeps-2')
    assert split.steered(r2) == [], split.steered(r2)


def test_a_step_that_owes_no_tool_advances_on_the_repeated_reply(split):
    s = split.build_split(STEP_PROSE)
    split.h.wire.answers['Assistant'] = lambda body, n: {'content': REPLY}
    r = split.ask(s)
    assert split.steered(r) == SUBS[:2], split.steered(r)
    assert r.reply == REPLY, repr(r.reply)
    assert split.rr.user_ledgers[s.up].tasks['action_1'].status == TaskStatus.COMPLETED


def test_a_different_reply_works_every_substep_as_before(split):
    s = split.build_split(STEP_PROSE)
    split.h.wire.answers['Assistant'] = lambda body, n: {'content': f'{REPLY} Part {n}.'}
    r = split.ask(s)
    assert split.steered(r) == SUBS, split.steered(r)
    assert split.statuses(s) == [TaskStatus.COMPLETED] * len(SUBS)


def test_a_tool_call_between_the_same_replies_works_every_substep(split):
    """Work was done for the sub-step, whatever the words say."""
    s = split.build_split(STEP_PROSE)

    def reads_then_repeats(body, n):
        if n % 2:
            return {'content': None, 'calls': [(READ, {'key': f'weather_{n}'})]}
        return {'content': REPLY}
    split.h.wire.answers['Assistant'] = reads_then_repeats
    r = split.ask(s)
    assert split.steered(r) == SUBS, split.steered(r)
    assert split.statuses(s) == [TaskStatus.COMPLETED] * len(SUBS)


def test_a_tool_the_step_still_owes_is_asked_for_not_passed_over(split):
    """The repeated reply ends the sub-steps, not the step: the gate refuses
    it and orders the save."""
    s = split.build_split(STEP_SAVE)
    split.h.wire.answers['Assistant'] = lambda body, n: {'content': REPLY}
    r = split.ask(s)
    assert split.steered(r) == SUBS[:2], split.steered(r)
    steers = steer_texts(r.messages)
    assert steers and SAVE in steers[0], steers[:1]
    assert TaskStatus.PENDING not in split.statuses(s)


def test_a_part_that_names_a_tool_is_steered_not_skipped(split):
    """The gate reads the step's words, never a part's: skipping this part
    finished the step with its save never asked for (rv_79b0 M1)."""
    parts = SUBS[:2] + [f'save the summary with {SAVE}', SUBS[3]]
    s = split.build_split(STEP_PROSE, parts)
    split.h.wire.answers['Assistant'] = lambda body, n: {'content': REPLY}
    r = split.ask(s)
    assert split.steered(r) == parts[:3], split.steered(r)
    assert split.statuses(s) == [TaskStatus.COMPLETED] * 3 + [TaskStatus.SKIPPED]


def test_the_first_reply_of_another_turn_is_not_a_repeat(split):
    """The mark belongs to one step of one turn."""
    rr = split.rr
    s = split.build_split(STEP_PROSE)
    task = rr.user_tasks[s.up]

    def repeats(action):
        return rr._reuse_substep_reply_repeats(s.up, action, s.group)
    s.group.messages[:] = [
        {'role': 'user', 'name': 'ChatInstructor',
         'content': rr._build_reuse_action_message(s.up, 1)},
        {'role': 'assistant', 'name': 'Assistant', 'content': REPLY}]
    with split.h.env.app.app_context():
        with turn('rq-a'):
            assert repeats(1) is False
            assert repeats(1) is True
            assert repeats(2) is False
        with turn('rq-b'):
            assert repeats(2) is False
        rr._stamp_action_evidence_watermark(s.up)
        assert task.substep_reply is None
