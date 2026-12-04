"""The CREATE chat stops at the first "needs the user" verdict, recovers from a
turn that ended on a tool call, and never shows a stub action as a dict.

MEASURED 2026-10-04, agent 20 (a gather-info salvage stub) / user 10202,
gui_app.log.1 17:10-17:16 and llm_outbound.jsonl.old (request
9b3ec1f8-...), 46 model calls:

  1. The stub's only action is the dict
         {'action': 'Respond to user', 'action_id': 1, 'status': 'pending'}
     (hart_intelligence_entry writes it at both salvage sites; 420 such
     configs were live), so every "Execute Action 1: ..." prompt and the
     help question the user finally read printed the dict verbatim:
         I need your input to finish building this agent. Step 1
         ("{'action': 'Respond to user', 'action_id': 1, 'status': 'pending'}")
  2. The StatusVerifier answered {"status": "pending",
     "can_perform_without_user_input": "no"} six times in the first turn.
     state_transition's USER-INPUT-GATE set the sticky flag each time and
     then RETURNED THE ASSISTANT, so the inner autogen chat ran on to its
     max_round=30 cap; each re-execution of "Respond to user" called
     send_message_to_user, which is the three greeting bubbles the user saw.
  3. Turn 2 hit the cap right after the model issued save_data_in_memory
     (17:16:36.515).  That unanswered tool call stayed the last group-chat
     message, and get_response_group's guard answered 'Processing a tool
     now please try later' to EVERY later message (four voice turns
     18:28-18:31), forever: the state is process memory.

Three contracts, each driven through the REAL code:
  - the gate ENDS the inner chat (state_transition returns None, the way the
    loop-break and the TERMINATE guard already do) once it flags an action;
  - a tool call orphaned by a turn that ended is settled (a tool message per
    unanswered id, carrying the historical placeholder so no reader takes
    it for a real result) and the turn runs; the turn is held only while
    ANOTHER thread is running this session's turn, the one case the guard
    was written for, and it answers the one held reply
    (held_for_another_turn_reply), never the canned line (walk 11-23);
  - a salvage-stub action reads as its text through the one CREATE-side
    constructor, create_action_with_ledger, so prompts and the help question
    say "Respond to user".
"""
import json
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip('autogen', reason='autogen not installed')

from core.constants import HISTORICAL_TOOL_PLACEHOLDER  # noqa: E402
from hartos import create_recipe as cr  # noqa: E402
from hartos import helper as h  # noqa: E402
from hartos.helper import Action  # noqa: E402
from hartos.lifecycle_hooks import (  # noqa: E402
    ActionState, clear_action_states, force_state_through_valid_path,
    get_action_state,
)
from hartos.threadlocal import thread_local_data  # noqa: E402

STUB = {'action': 'Respond to user', 'action_id': 1, 'status': 'pending'}
CANNED = 'Processing a tool now please try later'


def _create_key(user_prompt):
    """The running-turn registry's key for a CREATE session's turn: one
    registry in helper keyed by (session, group), CREATE's group 'create'."""
    return (user_prompt, cr._CREATE_GROUP)
POSTED = {'role': 'user', 'name': 'ChatInstructor',
          'content': 'Execute Action 1: Respond to user ,Latest User message: '
                     'Run a thought experiment'}


def _verdict(gate, status='pending'):
    """The StatusVerifier's live verdict shape, with the gate value under test."""
    return {'role': 'user', 'name': 'StatusVerifier', 'content': json.dumps({
        'status': status, 'action': 'Respond to user', 'action_id': 1,
        'message': 'the person has to say what the experiment is about',
        'can_perform_without_user_input': gate})}


def _send_pair(call_id, text):
    """A delivered send_message_to_user that declared nothing: an ask
    (send_is_ask)."""
    from tests.unit.test_completion_needs_real_work import _call, _result
    return [_call(call_id, 'send_message_to_user', json.dumps({'text': text})),
            _result(call_id, f'Message sent successfully to user with request_id: '
                             f'msg_{call_id}-intermediate')]


def _asked(monkeypatch, status, gate=None):
    """The step asked the person, then the verdict: the group log, registered
    as the session's group chat, where the gate's reader of the open ask
    (lifecycle_hooks.step_open_ask) looks.  Owner 2026-12-04: the step's
    open ask holds it, not the verdict's flag."""
    import hartos.lifecycle_hooks as lh
    group = SimpleNamespace(
        messages=[POSTED, *_send_pair('ask1', 'What should the experiment be about?'),
                  _verdict(gate, status=status)],
        agents=[])
    monkeypatch.setattr(lh, 'get_registered_groupchat', lambda _up: group)
    return group


def _answered(group, text):
    """The person's reply, as the next turn posts it, before the verdict."""
    group.messages.insert(-1, {'role': 'user', 'name': 'UserProxy', 'content': text})


@contextmanager
def _ledger_for(up, tmp_path, in_progress):
    """A real ledger holding action_1, registered for the session the way
    create_action_with_ledger registers it, so the gate's block, the reply's
    resume and the answer record go through the real hooks.  `in_progress`
    False leaves the task where block_for_user_input refuses it."""
    import hartos.lifecycle_hooks as L
    from agent_ledger.core import SmartLedger, Task, TaskStatus, TaskType
    led = SmartLedger(agent_id='gate', session_id=f'{up}_1',
                      ledger_dir=str(tmp_path))
    led.tasks['action_1'] = Task(task_id='action_1', description='Respond to user',
                                 task_type=TaskType.PRE_ASSIGNED)
    if in_progress:
        led.tasks['action_1'].status = TaskStatus.IN_PROGRESS
    L.register_ledger_for_session(up, led)
    try:
        yield led
    finally:
        with L._state_lock:
            L._ledger_registry.pop(up, None)
        cr.request_id_list.pop(up, None)


def _named(*args, **kwargs):
    """A distinct agent per constructor call, carrying the name create_agents
    gave it, so the selector's last_speaker.name comparisons are real."""
    agent = MagicMock()
    agent.name = kwargs.get('name', 'agent')
    return agent


@pytest.fixture
def selector(test_user_id, test_prompt_id, mock_flask_app, sample_config_json):
    """The REAL state_transition closure of create_agents, with autogen's
    constructors mocked (the same seam tests/unit/test_agent_creation.py
    uses), bound to a one-action task like agent 20's."""
    with _built_selector(test_user_id, test_prompt_id) as built:
        yield built


@pytest.fixture
def freed_selector(test_user_id, test_prompt_id, mock_flask_app, sample_config_json):
    """The same closure for a run its creator freed: an approved plan that
    chat()'s config-without-recipe branch finishes with autonomous=True, on
    the person's own request id (no daemon_ prefix)."""
    with _built_selector(test_user_id, test_prompt_id, autonomous=True) as built:
        yield built


@contextmanager
def _built_selector(test_user_id, test_prompt_id, autonomous=False):
    up = f'{test_user_id}_{test_prompt_id}'
    clear_action_states(up)
    cr._STATE_TRANSITION_LOOP_STATE.pop(up, None)
    task = Action(['Respond to user'])
    patches = [
        patch.object(cr, 'user_tasks', {up: task}),
        patch('hartos.create_recipe.config_list',
              [{'model': 'test', 'api_key': 'test'}]),
    ]
    mocks = {}
    for name in ('AssistantAgent', 'UserProxyAgent', 'GroupChat', 'GroupChatManager'):
        p = patch(f'hartos.create_recipe.autogen.{name}', side_effect=_named)
        patches.append(p)
        mocks[name] = p.start()
    for p in patches[:2]:
        p.start()
    try:
        out = cr.create_agents(test_user_id, task, test_prompt_id, autonomous=autonomous)
        select = mocks['GroupChat'].call_args.kwargs['speaker_selection_method']
        agents_object = out[6]
        verifier_prompt = next(
            c.kwargs['system_message'] for c in mocks['AssistantAgent'].call_args_list
            if c.kwargs.get('name') == 'StatusVerifier')
        yield SimpleNamespace(up=up, task=task, select=select,
                              assistant=agents_object['assistant'],
                              verify=agents_object['verify'],
                              chat_instructor=out[5],
                              verifier_prompt=verifier_prompt)
    finally:
        for p in reversed(patches):
            p.stop()
        clear_action_states(up)
        cr._STATE_TRANSITION_LOOP_STATE.pop(up, None)


class TestTheGateEndsTheInnerChat:

    def test_a_flagged_verdict_ends_the_chat_at_once(self, selector, monkeypatch):
        s = selector
        assert get_action_state(s.up, 1) != ActionState.TERMINATED
        group = _asked(monkeypatch, 'pending')
        chosen = s.select(s.verify, group)
        assert s.task._needs_user_input_action_id == 1, 'the gate did not flag'
        assert chosen is None, (
            'the gate flagged action 1 but handed the turn back to the '
            'Assistant: autogen then runs to max_round (30 rounds, three '
            'greeting bubbles, live 2026-10-04 17:10)')

    def test_an_unflagged_pending_verdict_still_routes_to_the_assistant(self, selector):
        s = selector
        group = SimpleNamespace(messages=[POSTED, _verdict('yes')], agents=[])
        chosen = s.select(s.verify, group)
        assert getattr(s.task, '_needs_user_input_action_id', None) is None
        assert chosen is s.assistant


class TestACompletedVerdictThatNeedsThePersonStillAsks:
    """#158, MEASURED 2026-10-30 on the installed desktop (hartos-f9's reading
    of the logs): the StatusVerifier answered {"status": "completed",
    "can_perform_without_user_input": "no"} for send_message_to_user steps
    whose text asked the child to reply (flow 1 agent 1793365817449 actions 3
    and 4 at 18:44:09 and 18:44:40, with the note "assumption of response";
    flow 7 agent 1793371954882 action 1 at 20:23:18).  The handler returned on
    `completed` before reading the flag, so a step the verifier itself said
    needed the person was closed, the model wrote the child's reply, and four
    agents banked flows whose recipes hold invented exchanges.  Those sends
    asked, so a completed verdict on such a step reads pending now and the
    gate holds it, whatever the verdict's flag says (owner 2026-12-04).
    """

    def test_a_completed_verdict_on_a_step_that_asked_flags_and_ends_the_chat(
            self, selector, monkeypatch):
        s = selector
        assert get_action_state(s.up, 1) != ActionState.TERMINATED
        group = _asked(monkeypatch, 'completed', 'yes')
        chosen = s.select(s.verify, group)
        assert s.task._needs_user_input_action_id == 1, (
            'a completed verdict closed a step that asked instead of waiting '
            'for the person (live 18:44:09, 18:44:40, 20:23:18 on 2026-10-30)')
        assert chosen is None, 'the gate must end the round so the OUTER loop asks'
        # G8: the step has asked already; the turn answers with the step's own
        # question (the ONE hold-reply rule).  After a restart it is on no
        # record and in no window: the plain line, never "Step 1 ... is
        # waiting for your reply", and no model is asked for it.
        assert s.task._needs_user_input_kind == 'awaiting_reply'
        import core.llm_json
        from hartos.lifecycle_hooks import HELD_STEP_FALLBACK_LINE
        with patch.object(core.llm_json, 'ask_model_json', return_value=None) as model:
            line = cr.held_step_reply(s.up, 1, 0, messages=[POSTED])
        assert line == HELD_STEP_FALLBACK_LINE, line
        assert not line.startswith('Step') and "isn't coming together" not in line, line
        assert not model.called, 'the model was asked for the held step line'

    def test_a_pending_step_that_asked_nothing_goes_back_to_the_agent(self, selector):
        """Owner 2026-12-04: the flag decides nothing; a pending step with no
        ask out is its agent's, on every build (owner 2026-11-04)."""
        s = selector
        group = SimpleNamespace(messages=[POSTED, _verdict('no', status='pending')], agents=[])
        assert s.select(s.verify, group) is s.assistant
        assert getattr(s.task, '_needs_user_input_action_id', None) is None

    def test_a_completed_verdict_without_no_still_goes_to_the_completion_owner(self, selector):
        """Preservation: the main-loop lifecycle hook stays the only completion
        owner; a plain completed verdict hands the turn to the ChatInstructor
        as before."""
        s = selector
        group = SimpleNamespace(
            messages=[POSTED, _verdict('yes', status='completed')], agents=[])
        chosen = s.select(s.verify, group)
        assert getattr(s.task, '_needs_user_input_action_id', None) is None
        assert chosen is s.chat_instructor

    def test_once_the_person_has_answered_the_step_closes(
            self, selector, tmp_path, monkeypatch):
        """hartos-f9's review of 51c6f6c2d: gating every `completed` + `no`
        asked without bound (the flag stays `no` after the reply, so a
        replay asked 7 times in 7 turns and the step never closed).  The
        answer the gate took lives on the ledger task (record_user_answer),
        and with the person's line in the window it closes the step's
        question (step_open_question), so the same verdict goes on."""
        s = selector
        asked = _asked(monkeypatch, 'completed', 'yes')
        with _ledger_for(s.up, tmp_path, in_progress=True):
            assert s.select(s.verify, asked) is None, 'precondition: the first ask'
            assert s.task._needs_user_input_action_id == 1
            # The person's next turn, through the create loop's own resume.
            cr.request_id_list[s.up] = 'user-request-1'
            assert cr._resume_prior_user_input_block(s.up, 'black holes') is True
            _answered(asked, 'black holes')
            chosen = s.select(s.verify, asked)
        assert getattr(s.task, '_needs_user_input_action_id', None) is None, (
            'the person already answered; asking again is the unbounded loop')
        assert chosen is s.chat_instructor

    def test_an_answer_the_ledger_could_not_block_for_still_closes_the_step(
            self, selector, tmp_path, monkeypatch):
        """block_for_user_input refuses a task that is not in progress (live
        2026-10-10, agent 54: a resumed session's FAILED action_2); the reply
        then releases the gate through ledger_holds_no_block with no resume.
        The answer must still be recorded, or the step's question stays
        open and every later verdict asks again (hartos-f9's reading of my
        first design).  A task that has only not started yet is resumed
        before the block now (_hold_for_the_person), so the refusal is the
        live FAILED task."""
        from agent_ledger.core import TaskStatus
        s = selector
        asked = _asked(monkeypatch, 'completed', 'yes')
        with _ledger_for(s.up, tmp_path, in_progress=False) as led:
            led.tasks['action_1'].status = TaskStatus.FAILED
            assert s.select(s.verify, asked) is None
            assert s.task._needs_user_input_action_id == 1
            assert led.tasks['action_1'].status.value != 'blocked', (
                'precondition: the ledger refused the block')
            cr.request_id_list[s.up] = 'user-request-2'
            assert cr._resume_prior_user_input_block(s.up, 'black holes') is True
            _answered(asked, 'black holes')
            chosen = s.select(s.verify, asked)
        assert getattr(s.task, '_needs_user_input_action_id', None) is None
        assert chosen is s.chat_instructor

    def test_an_answer_from_an_earlier_flow_does_not_close_this_flows_step(
            self, selector, tmp_path, monkeypatch):
        """action_id restarts per flow and the flow boundary keeps the ledger
        (create_action_with_ledger's reuse branch; add_actions_to_ledger
        skips a task id it already holds), so flow 1's action_1 is flow 0's
        task.  Flow 0's answer must not close flow 1's question."""
        s = selector
        asked = _asked(monkeypatch, 'completed', 'yes')
        with _ledger_for(s.up, tmp_path, in_progress=True):
            assert s.select(s.verify, asked) is None
            cr.request_id_list[s.up] = 'user-request-3'
            assert cr._resume_prior_user_input_block(s.up, 'black holes') is True
            _answered(asked, 'black holes')
            assert s.select(s.verify, asked) is s.chat_instructor, 'flow 0 closes'
            # Flow 1 is a later turn: the selector's stuck-loop guard counts
            # byte-identical verdicts within one turn and breaks at its
            # threshold, which is not the contract under test here.
            cr._STATE_TRANSITION_LOOP_STATE.pop(s.up, None)
            cr.recipe_for_persona[s.up] = 1
            try:
                # Flow 1's step 1 runs and puts its own question out.
                verdict = asked.messages.pop()
                asked.messages += [POSTED, *_send_pair('ask2', 'Which story tonight?'),
                                   verdict]
                chosen = s.select(s.verify, asked)
                flagged = s.task._needs_user_input_action_id
            finally:
                cr.initialise_current_flow_to_zero(s.up)
        assert flagged == 1, 'flow 1 has not been answered; it must ask'
        assert chosen is None

    def test_a_finished_action_keeps_its_route_to_the_completion_owner(
            self, selector, monkeypatch):
        """A completed verdict on an action already terminal has nothing left
        to ask about, even with its question still in the window: a finished
        step waits for nobody (lifecycle_hooks._verdict_the_question_holds,
        _should_block_on_user_input).  It goes to the completion owner, never
        to the Assistant (which would run the chat on).  Pins the terminal
        hunk the review found untested."""
        s = selector
        force_state_through_valid_path(s.up, 1, ActionState.TERMINATED,
                                       'flow-complete force')
        assert get_action_state(s.up, 1) == ActionState.TERMINATED
        group = _asked(monkeypatch, 'completed', 'no')
        chosen = s.select(s.verify, group)
        assert getattr(s.task, '_needs_user_input_action_id', None) is None
        assert chosen is s.chat_instructor

    def test_a_daemon_turn_has_nobody_to_ask_so_its_completed_closes(self, selector):
        """A daemon or flywheel dispatch has no person to answer.  Gating its
        `completed` + `no` parked the goal (the parent flow finished 3 of 3
        banked; the same flow under the gate paused at action 2 with 1
        banked); a step with no ask out closes as it did before 51c6f6c2d,
        and the flag decides nothing (owner 2026-12-04).  One whose send
        asked goes back to its agent, retried then handed to the owner
        (test_a_create_step_that_asked_waits_for_its_answer.py).  The one
        request discriminator decides (is_current_request_autonomous: a
        daemon_ id)."""
        s = selector
        previous_rid = thread_local_data.get_request_id()
        thread_local_data.set_request_id('daemon_goal_turn')
        try:
            group = SimpleNamespace(
                messages=[POSTED, _verdict('no', status='completed')], agents=[])
            chosen = s.select(s.verify, group)
        finally:
            thread_local_data.set_request_id(previous_rid or '')
        assert getattr(s.task, '_needs_user_input_action_id', None) is None
        assert chosen is s.chat_instructor


class TestARunItsCreatorFreedKeepsWorking:
    """Owner 2026-11-04: "the verifier used to flip to "yes" on its own so
    that it can progress autonomously when the creator has given it freedom".

    f31aff772 (2026-05-08) made every verifier "no" stop the round and stick
    until the person replies, for an interactive build that faked "Sitemap
    structure confirmed".  It never asked whether the run was freed.  MEASURED
    live 2026-11-04, Reel Studio (agent 342), an approved plan finished by
    chat()'s resume branch: the verifier said "no" on step 2 ("Extract the key
    visual elements and transitions from each clip"), a step that asks the
    person nothing, at 12:50:36 and again at 13:00:43; the gate ended both
    rounds and the person was sent "Step 2 ... isn't coming together".

    A freed run's pending step goes back to the agent, which asks the person
    itself if it really must; the loop's existing bounds (3 attempts, 30
    rounds, 30 minutes) end in _ask_for_help as before.  A step whose ask to
    the person is open still waits for the reply (owner 2026-12-04).
    """

    def test_a_verifier_no_on_a_pending_step_goes_back_to_the_agent(self, freed_selector):
        s = freed_selector
        group = SimpleNamespace(messages=[POSTED, _verdict('no')], agents=[])
        chosen = s.select(s.verify, group)
        assert getattr(s.task, '_needs_user_input_action_id', None) is None, (
            'a freed run was stopped to ask the person (342 step 2, 12:50:36)')
        assert chosen is s.assistant

    def test_a_step_that_asked_the_person_still_waits_for_the_reply(
            self, freed_selector, monkeypatch):
        s = freed_selector
        group = _asked(monkeypatch, 'completed', 'yes')
        assert s.select(s.verify, group) is None
        assert s.task._needs_user_input_action_id == 1
        assert s.task._needs_user_input_kind == 'awaiting_reply'

    def test_its_verifier_is_not_told_to_keep_a_no(self, freed_selector):
        prompt = freed_selector.verifier_prompt
        assert 'USER-INPUT GATE (HARD RULE)' not in prompt
        assert 'can_perform_without_user_input' not in prompt
        # The rest of the verifier's contract is unchanged.
        assert 'Completion evidence rule' in prompt
        assert 'Status Verification Agent' in prompt

    def test_no_build_tells_the_verifier_the_old_flag(self, selector):
        """Owner 2026-12-04: the flag is gone, so no verifier is asked for it
        or told to keep it; the HARD RULE went with it."""
        assert 'USER-INPUT GATE (HARD RULE)' not in selector.verifier_prompt
        assert 'can_perform_without_user_input' not in selector.verifier_prompt


@pytest.fixture
def session(test_user_id, test_prompt_id, mock_flask_app):
    """A cached CREATE session whose last group-chat message is an unanswered
    tool call: what agent 20's session looked like from 17:16:36 on."""
    up = f'{test_user_id}_{test_prompt_id}'
    clear_action_states(up)
    task = Action(['Respond to user'])
    task._needs_user_input_action_id = 1
    task._needs_user_input_kind = 'human_required'
    orphan = {'role': 'assistant', 'name': 'Helper', 'content': None,
              'tool_calls': [{'id': 'call_memo_1', 'type': 'function',
                              'function': {'name': 'save_data_in_memory',
                                           'arguments': '{"key": "thought_experiment_concept"}'}}]}
    group_chat = SimpleNamespace(messages=[
        POSTED,
        {'role': 'user', 'name': 'Assistant',
         'content': 'Could you say what the experiment is about?'},
        orphan,
    ])
    agents_object = {k: MagicMock() for k in ('user', 'helper', 'assistant', 'verify', 'executor')}
    chat_instructor = MagicMock()
    chat_instructor.chat_messages = {}
    cached = (MagicMock(), agents_object['assistant'], agents_object['executor'],
              group_chat, MagicMock(), chat_instructor, agents_object)
    patches = [
        patch.object(cr, 'user_tasks', {up: task}),
        patch.object(cr, 'user_agents', {up: cached}),
        patch.object(cr, 'messages', {up: [{'role': 'user', 'content': 'Run a thought experiment'}]}),
        patch.object(cr, 'request_id_list', {up: 'req-live-1'}),
        patch.object(cr, '_resume_prior_user_input_block', return_value=False),
        patch.object(cr, '_attach_for_create_turn'),
    ]
    for p in patches:
        p.start()
    previous_rid = thread_local_data.get_request_id()
    thread_local_data.set_request_id('req-live-1')
    try:
        yield SimpleNamespace(up=up, task=task, group_chat=group_chat,
                              agents_object=agents_object, orphan=orphan,
                              user_id=test_user_id, prompt_id=test_prompt_id)
    finally:
        thread_local_data.set_request_id(previous_rid or '')
        for p in reversed(patches):
            p.stop()
        clear_action_states(up)


class TestAnOrphanedToolCallIsSettled:

    def test_the_orphan_is_closed_and_the_turn_runs(self, session):
        s = session
        reply = cr.get_response_group(s.user_id, 'ok, a philosophical one', s.prompt_id)
        assert reply != CANNED, (
            "the session answered the canned line to a message with no turn "
            "in flight: that is the 'Processing a tool now please try later' "
            "forever of 2026-10-04 18:28-18:31")
        s.agents_object['user'].initiate_chat.assert_called_once()
        assert not cr.has_pending_tool_calls(s.group_chat.messages)
        settled = s.group_chat.messages[-1]
        assert settled['role'] == 'tool'
        assert h.answered_call_ids(settled) == {'call_memo_1'}
        # The historical placeholder, the one vocabulary every reader knows
        # means "no real result": the fabrication gate must not take the
        # settle for the tool having run.
        assert settled['content'] == HISTORICAL_TOOL_PLACEHOLDER
        # The orphan itself stays in the record; only its answer slot is filled.
        assert s.orphan in s.group_chat.messages
        # Still blocked on the user, so the turn asks (with the TEXT, no dict).
        assert reply == cr._needs_input_reply(1, 'Respond to user')

    def test_the_turn_is_held_while_another_thread_runs_this_session(self, session):
        """The one case the guard was written for: another thread runs this
        session's turn and owns the tool call.  The turn is held with the
        one held reply (core.agent_tools.held_for_another_turn_reply), which
        every reader knows as "this message was not read, send it again"."""
        from core.agent_tools import (held_for_another_turn_reply,
                                      is_held_for_another_turn)
        s = session
        reply = _turn_while_another_runs(s, 'and again')
        assert reply != CANNED, (
            "the held turn answered the canned line, which no reader knows "
            "as held: walk 11-23, Reel Studio 342, 17:14:46")
        assert reply == held_for_another_turn_reply()
        assert is_held_for_another_turn(reply)
        s.agents_object['user'].initiate_chat.assert_not_called()
        assert cr.has_pending_tool_calls(s.group_chat.messages), \
            'a turn in flight owns that tool call; nothing may settle it'

    def test_a_resumed_build_turn_met_by_a_running_tool_is_held_not_dropped(self, session):
        """Walk 11-23, Reel Studio 342: her answer came while another turn
        of the build ran a tool.  The turn answered 'Processing a tool now
        please try later', which _resumed_build_reply does not know as a
        stop, so she was told her message is "not given to it" (17:14:46).
        The reply she reads must be the held reply: send it again."""
        from core.agent_tools import held_for_another_turn_reply
        s = session
        reply = _turn_while_another_runs(s, 'the logo is the blue one')
        told = _resumed_build_reply()(reply, s.user_id, s.prompt_id,
                                      '"Reel Studio"')
        assert 'not given to it' not in told, told
        assert told == held_for_another_turn_reply()


def _turn_while_another_runs(s, text):
    """get_response_group on the session while ANOTHER thread is marked as
    running this session's turn (it owns the unanswered tool call)."""
    other = []
    t = threading.Thread(target=lambda: other.append(threading.get_ident()))
    t.start()
    t.join()
    cr._TURNS_IN_FLIGHT[_create_key(s.up)] = {other[0]: 1}
    try:
        return cr.get_response_group(s.user_id, text, s.prompt_id)
    finally:
        cr._TURNS_IN_FLIGHT.pop(_create_key(s.up), None)


def _resumed_build_reply():
    """hart_intelligence_entry._resumed_build_reply, the one rule a resumed
    build's reply goes through before the person reads it, taken from the
    source by AST (importing the module starts the whole backend), with the
    build holding no step for this person."""
    import ast
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(
        cr.__file__))), 'hart_intelligence_entry.py')
    with open(path, encoding='utf-8') as f:
        tree = ast.parse(f.read())
    fns = [n for n in tree.body if isinstance(n, ast.FunctionDef)
           and n.name == '_resumed_build_reply']
    assert len(fns) == 1, f'expected one _resumed_build_reply in {path}'
    module = ast.Module(body=fns, type_ignores=[])
    ns = {'build_holds_a_step_for_the_person': lambda uid, pid: False}
    exec(compile(module, path, 'exec'), ns)
    return ns['_resumed_build_reply']


def test_the_turn_marker_is_per_session_and_re_entrant():
    """recipe() marks the thread running a session's turn.  get_response_group
    re-enters itself (safe_action_boundary_check, the flow-increment sites),
    so the same thread entering again is still the one turn, and only a
    DIFFERENT thread counts as a turn in flight."""
    up = 'marker_probe_session'
    me = threading.get_ident()
    assert not cr._another_turn_in_flight(up)
    with cr._turn_in_flight(up):
        assert not cr._another_turn_in_flight(up)
        with cr._turn_in_flight(up):
            assert cr._TURNS_IN_FLIGHT[_create_key(up)] == {me: 2}
        assert cr._TURNS_IN_FLIGHT[_create_key(up)] == {me: 1}, \
            'the inner exit must not clear the outer turn'
        seen = []
        t = threading.Thread(target=lambda: seen.append(cr._another_turn_in_flight(up)))
        t.start()
        t.join()
        assert seen == [True]
    assert _create_key(up) not in cr._TURNS_IN_FLIGHT


def test_a_turn_that_ends_does_not_unmark_a_turn_still_running():
    """Review of ff160f057 (2026-10-05): with ONE owner per session, three
    overlapping /chat requests emptied the table when the first returned, and
    the third request then settled the second's live tool call.  Every running
    thread is counted on its own."""
    up = 'marker_overlap_probe'
    first_in, first_may_leave, first_left = (threading.Event(), threading.Event(),
                                             threading.Event())
    second_in, second_may_leave = threading.Event(), threading.Event()

    def first():
        with cr._turn_in_flight(up):
            first_in.set()
            first_may_leave.wait(10)
        first_left.set()

    def second():
        with cr._turn_in_flight(up):
            second_in.set()
            second_may_leave.wait(10)

    t1, t2 = threading.Thread(target=first), threading.Thread(target=second)
    t1.start()
    assert first_in.wait(10)
    t2.start()
    assert second_in.wait(10)
    first_may_leave.set()
    assert first_left.wait(10)
    try:
        # This thread is the third request: the second turn is still running.
        assert cr._another_turn_in_flight(up), (
            'the first turn ending unmarked the second, still running')
    finally:
        second_may_leave.set()
        t1.join(10)
        t2.join(10)
    assert not cr._another_turn_in_flight(up)
    assert _create_key(up) not in cr._TURNS_IN_FLIGHT


def test_the_settle_reaches_every_agents_own_history(session):
    """The model reads each agent's own history, not the group list, and there
    the orphaned call was still the newest assistant tool call, which
    ToolMessageHandler leaves alone as 'active'.  The settle goes where
    run_chat puts a reply: through the manager to every agent."""
    s = session
    a1, a2 = MagicMock(), MagicMock()
    a1.name, a2.name = 'Assistant', 'Helper'
    s.group_chat.agents = [a1, a2]
    manager = cr.user_agents[s.up][4]
    cr.get_response_group(s.user_id, 'ok, a philosophical one', s.prompt_id)
    sent_to = [c.args[1] for c in manager.send.call_args_list]
    assert sent_to == [a1, a2], manager.send.call_args_list
    for c in manager.send.call_args_list:
        msg = c.args[0]
        assert msg['role'] == 'tool'
        assert h.answered_call_ids(msg) == {'call_memo_1'}
        assert c.kwargs == {'request_reply': False, 'silent': True}


class TestAStubActionReadsAsItsText:

    @staticmethod
    def _build(actions, up):
        from agent_ledger.backends import InMemoryBackend
        with patch.object(cr, 'get_production_backend', lambda *a, **k: InMemoryBackend()), \
                patch.object(cr, 'user_ledgers', {}), \
                patch.object(cr, 'user_delegation_bridges', {}):
            return cr.create_action_with_ledger(actions, 7, 20, up, flow_id=0)

    def test_the_salvage_dict_becomes_its_text(self, mock_flask_app):
        task = self._build([dict(STUB)], 'stub_text_probe_1')
        assert task.get_action(0) == 'Respond to user'
        assert task.ledger.tasks['action_1'].description == 'Respond to user'
        assert cr._needs_input_reply(1, task.get_action(0)) == (
            cr._needs_input_reply(1, 'Respond to user'))
        assert "{'action'" not in cr._needs_input_reply(1, task.get_action(0))

    def test_other_shapes_are_left_alone(self, mock_flask_app):
        rich = {'action': 'Search the web for the three sources',
                'action_id': 1, 'status': 'pending', 'tool_name': 'google_search'}
        task = self._build(['Plain text action', rich], 'stub_text_probe_2')
        assert task.get_action(0) == 'Plain text action'
        assert task.get_action(1) is rich
