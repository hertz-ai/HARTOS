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
current action was dispatched.  _stamp_action_evidence_watermark stamped it
only where the advance moves current_action (_advance_reuse_action), which
its docstring called "the ONE site that writes current_action".  It was not:
the run boundary rewinds current_action to 1
(lifecycle_hooks._reset_finished_pointer, from chat_agent's
clear_action_states) and stamped nothing, so the new run's action 1 kept
the previous run's last watermark and took any call made after it as its
own.

THE RULE.  A rewind starts a new run, and a new run starts a new window:
when the run boundary rewinds, the watermark is stamped again, through the
one stamp.  A turn that continues a run keeps its window (a step's earlier
ask is still its own).

Real code: chat_agent, its run boundary, the watermark stamp, the gate, the
state machine, the ledger and an autogen group chat.  Only the model seats
are stand-ins: get_agent_response plays the turn's tool calls into the
group log and asks the real gate, at that point, what step 1 still owes.

    python -m pytest tests/unit/test_a_new_run_never_takes_the_last_runs_send.py --noconftest -q
"""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask

SEND, UID = 'send_message_to_user', 'get_user_id'
GREET = 'get_user_id, then send_message_to_user: greet the person by name'
ASK = 'send_message_to_user: ask the person which city they live in'
SAVE = 'save the city the person gave'
DEFAULT = [{'model': 'free-model', 'api_key': 'k', 'base_url': 'http://127.0.0.1:9/v1'}]
USER_ID, PROMPT_ID = 'new_run_window', 361
KEY = f'{USER_ID}_{PROMPT_ID}'


def _dispatch(n, text):
    return {'role': 'user', 'name': 'ChatInstructor',
            'content': f'Perform this action -> Action #{n}: {text}'}


def _call(cid, fn, args):
    return {'role': 'assistant', 'name': 'Helper', 'content': None,
            'tool_calls': [{'id': cid, 'type': 'function',
                            'function': {'name': fn, 'arguments': json.dumps(args)}}]}


def _result(cid, body):
    return {'role': 'tool', 'name': 'Executor', 'content': body,
            'tool_responses': [{'tool_call_id': cid, 'role': 'tool', 'content': body}]}


def _sent(cid, request_id):
    return [_call(cid, SEND, {'text': 'Hello there', 'expects_reply': False}),
            _result(cid, f'Message sent successfully to user with request_id: {request_id}')]


def _uid(cid):
    return [_call(cid, UID, {}), _result(cid, '{"user_id": "x"}')]


def _verdict(n, status='completed'):
    return {'role': 'user', 'name': 'StatusVerifier',
            'content': json.dumps({'status': status, 'action_id': n})}


@pytest.fixture
def session(monkeypatch, tmp_path):
    """A warm REUSE session of one person and one agent, its group chat
    registered, as a previous turn leaves it.  ``build(actions)`` makes it;
    ``turn(request_id, played)`` runs one chat_agent turn whose model seats
    append ``played`` and return the gate's reading of the current action."""
    from autogen import ConversableAgent, GroupChat, GroupChatManager
    from hartos import reuse_recipe as rr
    from hartos import lifecycle_hooks
    InMemoryBackend = pytest.importorskip('agent_ledger.backends').InMemoryBackend

    monkeypatch.chdir(tmp_path)
    import core.cache_loaders as _cl
    monkeypatch.setattr(_cl, 'AGENT_DATA_DIR', str(tmp_path / 'agent_data'))
    for name in ('user_agents', 'role_agents', 'user_journey', 'user_tasks',
                 'user_ledgers', 'recipes', 'agent_data', 'llm_call_track',
                 'request_id_list', 'recent_file_id', '_reuse_resteer_counts',
                 '_reuse_fab_pending', '_reuse_pending_counts', '_reuse_pending_reply'):
        monkeypatch.setattr(rr, name, {}, raising=False)
    monkeypatch.setattr(rr, 'config_list', list(DEFAULT))
    monkeypatch.setattr(rr, 'create_schedule', Mock())
    monkeypatch.setattr(rr, 'send_message_to_user1', Mock())
    monkeypatch.setattr(rr, 'get_role', Mock(return_value='Executor'))
    context = Flask(__name__).app_context()
    context.push()

    def agent(name, llm_config=False):
        return ConversableAgent(name, llm_config=llm_config, human_input_mode='NEVER',
                                code_execution_config=False)

    tools = [{'type': 'function', 'function': {'name': n, 'parameters': {}}}
             for n in (UID, SEND)]
    helper = agent('Helper', {'config_list': list(DEFAULT), 'cache_seed': None,
                              'tools': tools})
    assistant, executor, verifier, user, instructor = map(
        agent, ('Assistant', 'Executor', 'StatusVerifier', 'User', 'ChatInstructor'))
    gc = GroupChat(agents=[assistant, helper, executor, verifier, user, instructor],
                   messages=[], max_round=10)
    manager = GroupChatManager(gc, llm_config=False)
    seen = {}

    def get_agent_response(*_args, **_kwargs):
        """The model seats: the turn's own tool calls, then the gate."""
        gc.messages.extend(seen['played'])
        aid = rr.user_tasks[KEY].current_action
        seen['unrun'] = rr._reuse_fabricated_tools(KEY, aid, gc, list(gc.agents))
        return 'ok'

    monkeypatch.setattr(rr, 'get_agent_response', get_agent_response)

    def build(texts):
        actions = [{'action': t, 'action_id': i, 'recipe': []}
                   for i, t in enumerate(texts, start=1)]
        rr.user_tasks[KEY] = rr.Action(actions)
        rr.recipes[KEY] = {'actions': actions}
        lifecycle_hooks.clear_action_states(KEY)
        ledger = rr.create_ledger_from_actions(
            user_id=USER_ID, prompt_id=PROMPT_ID, actions=actions,
            backend=InMemoryBackend(), flow_id=0)
        rr.user_ledgers[KEY] = ledger
        lifecycle_hooks.register_ledger_for_session(KEY, ledger)
        rr.user_tasks[KEY].set_ledger(ledger)
        lifecycle_hooks.register_groupchat_for_session(KEY, gc)
        rr.user_agents[KEY] = (assistant, user, gc, manager, helper, None,
                               None, None, None, None, instructor, {})
        rr.user_journey[KEY] = 'UseBot'
        rr.llm_call_track[KEY] = {'count': 0, 'original_prompt': False}
        assert rr._start_reuse_action(KEY, 1, 'test start')

    def advance_to(next_id):
        """What the advance (_advance_reuse_action) does to the pointer and
        the window, its own two lines: move current_action, then stamp the
        watermark through the one stamp."""
        rr.user_tasks[KEY].current_action = next_id
        rr._stamp_action_evidence_watermark(KEY)

    def turn(request_id, played):
        seen['played'] = played
        seen.pop('unrun', None)
        assert rr.chat_agent(USER_ID, 'hi', PROMPT_ID, None, request_id) == 'ok'
        return seen['unrun']

    try:
        yield SimpleNamespace(rr=rr, L=lifecycle_hooks, gc=gc, build=build,
                              advance_to=advance_to, turn=turn)
    finally:
        lifecycle_hooks._ledger_registry.pop(KEY, None)
        lifecycle_hooks._groupchat_registry.pop(KEY, None)
        lifecycle_hooks.clear_action_states(KEY)
        context.pop()


def test_the_previous_runs_late_send_is_not_the_new_runs_send(session):
    """The live shape: a one-step agent's turn finished (pointer past the
    end), then its synthesis round sent after the advance stamped the
    window.  The next turn's run starts over; its step 1 read the user id
    and sent nothing, so its send is still owed."""
    s = session
    s.build([GREET])
    s.gc.messages.extend([_dispatch(1, GREET), *_uid('c_uid_1'),
                          *_sent('c_send_1', 'req-1'), _verdict(1)])
    s.advance_to(2)                                       # past the end of 1
    s.gc.messages.extend(_sent('c_late', 'req-1'))        # the synthesis round's send

    unrun = s.turn('req-2', [_dispatch(1, GREET), *_uid('c_uid_2'), _verdict(1)])

    assert s.rr.user_tasks[KEY].current_action == 1, 'the run boundary rewinds'
    assert unrun == [SEND], unrun


def test_a_run_that_ended_on_a_given_up_step_starts_a_new_window(session):
    """The other rewind: the final step GAVE_UP, so the pointer stays on 1
    and only the run's start moves (live 14:48:39, rid gx1v27: "final
    action 1/1 is gave_up").  Every call of the given-up run came after its
    window opened; none of them is the new run's."""
    s = session
    s.build([GREET])
    s.gc.messages.extend([_dispatch(1, GREET), *_uid('c_uid_1'),
                          *_sent('c_send_1', 'req-1'), _verdict(1)])
    s.L.force_state_through_valid_path(KEY, 1, s.L.ActionState.GAVE_UP,
                                       'test: the previous run gave up')
    began = s.rr.user_tasks[KEY].run_started_at

    unrun = s.turn('req-2', [_dispatch(1, GREET), _verdict(1)])

    assert s.rr.user_tasks[KEY].run_started_at != began, 'a new run started'
    assert sorted(unrun) == sorted([UID, SEND]), unrun


def test_a_turn_that_continues_the_run_keeps_its_window(session):
    """No rewind, no new window: step 2 asked in the earlier turn and waits
    for the answer.  The ask is step 2's own work, so this turn does not
    owe it again (a re-steer would ask the person twice)."""
    s = session
    s.build([GREET, ASK, SAVE])
    s.gc.messages.extend([_dispatch(1, GREET), *_uid('c_uid_1'),
                          *_sent('c_send_1', 'req-1'), _verdict(1)])
    s.advance_to(2)
    s.gc.messages.extend([_dispatch(2, ASK), *_sent('c_ask', 'req-1'),
                          _verdict(2, 'pending')])

    unrun = s.turn('req-2', [])

    assert s.rr.user_tasks[KEY].current_action == 2, 'a continuation keeps its place'
    assert unrun == [], unrun
