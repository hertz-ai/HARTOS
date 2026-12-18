"""Role selection must enter the same replay loop as an existing session.

Run real AutoGen agents and the real replay/evidence code. Only model replies,
agent construction, scheduling and outward delivery are controlled boundaries.
"""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask


@pytest.fixture
def replay(monkeypatch, tmp_path):
    from autogen import Agent, ConversableAgent, GroupChat, GroupChatManager
    from hartos import reuse_recipe as rr
    from hartos import lifecycle_hooks
    from integrations.agent_engine import budget_gate
    InMemoryBackend = pytest.importorskip('agent_ledger.backends').InMemoryBackend

    # create_ledger_from_actions scans the node's agent-data folder for a
    # resumable session; a stale one from an earlier run in the real tree
    # must not be adopted.
    monkeypatch.chdir(tmp_path)
    import core.cache_loaders as _cl
    monkeypatch.setattr(_cl, 'AGENT_DATA_DIR', str(tmp_path / 'agent_data'))
    created_keys = []

    for name in ('user_agents', 'role_agents', 'user_journey', 'user_tasks',
                 'user_ledgers', 'recipes', 'agent_data', 'llm_call_track',
                 'request_id_list', 'recent_file_id', '_reuse_resteer_counts',
                 '_reuse_fab_pending', '_reuse_pending_counts'):
        monkeypatch.setattr(rr, name, {})
    schedule = Mock()
    monkeypatch.setattr(rr, 'create_schedule', schedule)
    monkeypatch.setattr(rr, 'send_message_to_user1', Mock())
    monkeypatch.setattr(budget_gate, 'charge_goal_work_completed', Mock())
    get_role = Mock(return_value='Reader')
    monkeypatch.setattr(rr, 'get_role', get_role)

    def build(prompt_id=42, journey='Roles', withhold_first=False):
        key = f'role_handoff_test_{prompt_id}'
        user_id = 'role_handoff_test'
        actions = [
            {'action': f'Read item {i}', 'action_id': i,
             'can_perform_without_user_input': 'yes',
             'recipe': [{'steps': f'Read item {i}', 'tool_name': 'read_item'}]}
            for i in (1, 2)
        ]
        executed, dispatched, steers = [], [], []

        def agent(name):
            return ConversableAgent(
                name, llm_config=False, human_input_mode='NEVER',
                code_execution_config=False, max_consecutive_auto_reply=20)

        assistant, helper, executor, verifier = map(
            agent, ('Assistant', 'Helper', 'Executor', 'StatusVerifier'))
        user, instructor = agent('User'), agent('ChatInstructor')

        def read_item(item: int) -> str:
            executed.append(item)
            return f'Item {item}: observed value {item * 10}'

        executor.register_for_execution(name='read_item')(read_item)
        # Names are attachable to the real execution seat; the evidence gate
        # must see actual tool results before it credits either action.
        assistant._hart_core_tools = [('read_item', 'Read an item', read_item)]
        first_proposal = True

        def assistant_reply(recipient, messages=None, sender=None, config=None):
            nonlocal first_proposal
            content = messages[-1].get('content') or ''
            if rr._REUSE_SYNTHESIS_ANSWER_SHAPE in content:
                return True, json.dumps({'message2userfinal': 'Observed values: 10 and 20.'})
            aid = rr.user_tasks[key].current_action
            if withhold_first and first_proposal:
                first_proposal = False
                return True, 'The item is complete.'
            first_proposal = False
            return True, {'content': '', 'tool_calls': [{
                'id': f'item_{aid}_{len(executed)}', 'type': 'function',
                'function': {'name': 'read_item',
                             'arguments': json.dumps({'item': aid})}}]}

        def verdict_reply(recipient, messages=None, sender=None, config=None):
            return True, json.dumps({'status': 'completed',
                                     'action_id': rr.user_tasks[key].current_action})

        assistant.register_reply([Agent, None], assistant_reply)
        verifier.register_reply([Agent, None], verdict_reply)

        def select(last, group):
            if last in (user, instructor):
                content = group.messages[-1]['content']
                steers.append(content)
                if rr._REUSE_ACTION_MESSAGE_PREFIX in content:
                    dispatched.append(rr.user_tasks[key].current_action)
                return assistant
            if last is assistant:
                return executor if group.messages[-1].get('tool_calls') else verifier
            return verifier

        gc = GroupChat(agents=[assistant, helper, executor, verifier, user, instructor],
                       messages=[], max_round=8, speaker_selection_method=select,
                       allow_repeat_speaker=False)
        manager = GroupChatManager(gc, llm_config=False,
                                   is_termination_msg=rr._reuse_group_terminate)
        agents = (assistant, user, gc, manager, helper, None,
                  None, None, None, None, instructor, {})

        def create(*args):
            # Mirrors what the real create_agents_for_user leaves behind: a
            # fresh Action, one durable ledger task per action registered for
            # auto-sync (completion is refused without it since a34e6489f,
            # see lifecycle_hooks._record_verifier_evidence), and action 1
            # started through the production helper.
            rr.user_tasks[key] = rr.Action(actions)
            rr.recipes[key] = {'actions': actions}
            lifecycle_hooks.clear_action_states(key)
            ledger = rr.create_ledger_from_actions(
                user_id=user_id, prompt_id=prompt_id, actions=actions,
                backend=InMemoryBackend(), flow_id=0)
            assert set(ledger.tasks) >= {'action_1', 'action_2'}
            rr.user_ledgers[key] = ledger
            lifecycle_hooks.register_ledger_for_session(key, ledger)
            rr.user_tasks[key].set_ledger(ledger)
            created_keys.append(key)
            assert rr._start_reuse_action(key, 1, 'test start')
            return agents

        create_main = Mock(side_effect=create)
        monkeypatch.setattr(rr, 'create_agents_for_user', create_main)
        role_chat = SimpleNamespace(messages=[])
        role_proxy = Mock()

        def picks_the_role(*_a, **_k):
            # What a role pick leaves in the log: update_persona answers
            # 'terminate', then the chat's TERMINATE.  A TERMINATE with no
            # saved pick moves no one on (review of a4afb2b15).
            role_chat.messages.append({'name': 'Helper', 'role': 'tool', 'content': 'terminate'})
            role_chat.messages.append(
                {'name': 'assistant', 'role': 'assistant', 'content': 'TERMINATE'})
        role_proxy.initiate_chat.side_effect = picks_the_role
        roles = (None, role_proxy, role_chat, None, None, journey == 'single')
        monkeypatch.setattr(rr, 'create_agents_for_role', Mock(return_value=roles))
        if journey == 'Roles':
            rr.user_journey[key] = 'Roles'
            rr.role_agents[key] = roles
        elif journey == 'cached':
            rr.user_agents[key] = create()
            rr.user_journey[key] = 'UseBot'
            rr.llm_call_track[key] = {'count': 7, 'original_prompt': False}

        return SimpleNamespace(rr=rr, key=key, user_id=user_id, prompt_id=prompt_id,
                               executed=executed, dispatched=dispatched, steers=steers,
                               gc=gc, schedule=schedule, role_chat=role_chat,
                               role_proxy=role_proxy, create_main=create_main,
                               get_role=get_role, lifecycle=lifecycle_hooks)

    with Flask(__name__).app_context():
        yield build

    # The ledger and group-chat registries are process-global; leaving this
    # test's entries behind would hand the next test (or file) a ledger it
    # never built.
    for key in created_keys:
        lifecycle_hooks._ledger_registry.pop(key, None)
        lifecycle_hooks._groupchat_registry.pop(key, None)
        lifecycle_hooks.clear_action_states(key)


@pytest.mark.parametrize('journey,prompt_id', [
    ('Roles', 42), ('Roles', '42'),
    ('Roles', '477c4c1d-7cb8-40b1-a9bc-22bb0d843105'),
    ('cached', 42), ('single', 42),
])
def test_replay_completes_and_delivers_answer(replay, journey, prompt_id):
    run = replay(prompt_id, journey)
    reply = run.rr.chat_agent(run.user_id, 'Reader; run the saved work',
                              prompt_id, 'file-7', 'request-8')

    assert reply == 'Observed values: 10 and 20.'
    assert run.executed == [1, 2]
    assert run.dispatched == [1, 2]
    # Guard: the person's words reach the first order once, whichever way
    # the session came to be (a role pick, a stored session, one persona).
    assert run.steers[0].count('Reader; run the saved work') == 1
    assert run.steers[0].count(run.rr._REUSE_ACTION_MESSAGE_PREFIX) == 1
    assert run.rr.user_tasks[run.key].current_action == 3
    assert run.lifecycle.get_registered_groupchat(run.key) is run.gc
    assert run.rr.user_journey[run.key] == 'UseBot'
    assert run.schedule.call_count == (0 if journey == 'cached' else 1)
    assert run.create_main.call_count == (0 if journey == 'cached' else 1)
    assert run.rr.request_id_list[run.key] == 'request-8'
    assert run.rr.recent_file_id[run.user_id] == 'file-7'
    assert run.rr.llm_call_track[run.key] == {'count': 0, 'original_prompt': True}
    run.get_role.assert_called_with(run.user_id, prompt_id)


def _role_chat_as_autogen_keeps_it(run, settles):
    """The persona chat's log as autogen leaves it: each turn's text is one
    message of the user agent, then the assistant's question, or (``settles``)
    update_persona's 'terminate' and the chat's TERMINATE."""
    run.role_proxy.name = 'user'

    def turn(*_a, **k):
        log = run.role_chat.messages
        log.append({'name': 'user', 'role': 'user', 'content': k['message']})
        if settles(k['message']):
            log.append({'name': 'Helper', 'role': 'tool', 'content': 'terminate'})
            log.append({'name': 'assistant', 'role': 'assistant', 'content': 'TERMINATE'})
        else:
            log.append({'name': 'assistant', 'role': 'assistant',
                        'content': 'Which role would you like?'})
    run.role_proxy.initiate_chat.side_effect = turn


def test_what_a_person_said_before_picking_a_role_reaches_the_first_order(replay):
    """Live 18 Dec 2026 (installed #55 and #56, a first visit to the speech
    agent): the person gave their name, was asked which persona they were,
    answered, and was asked for the name.  The persona answer's request built
    the main group and handed it that answer alone: the name stood in 0 of 7
    and 0 of 24 main-group bodies.

    RED on the parent: the first order carries 'Reader' only."""
    run = replay()
    _role_chat_as_autogen_keeps_it(run, settles=lambda said: said == 'Reader')

    asked = run.rr.chat_agent(run.user_id, 'Hi, I am Zoey', run.prompt_id, None, 'request-12')
    assert asked == 'Which role would you like?'
    run.create_main.assert_not_called()

    reply = run.rr.chat_agent(run.user_id, 'Reader', run.prompt_id, None, 'request-13')
    assert reply == 'Observed values: 10 and 20.'
    first_order = run.steers[0]
    assert first_order.count('Hi, I am Zoey') == 1
    assert first_order.index('Hi, I am Zoey') < first_order.index('Reader')
    assert first_order.count(run.rr._REUSE_ACTION_MESSAGE_PREFIX) == 1


def test_a_role_given_in_the_first_message_reaches_the_first_order_once(replay):
    """Guard (passes on the parent): one message that also picks the role is
    carried once, not doubled by the persona chat's copy of it."""
    run = replay()
    _role_chat_as_autogen_keeps_it(run, settles=lambda said: True)

    run.rr.chat_agent(run.user_id, 'I am Zoey, the Reader', run.prompt_id, None, 'request-14')
    assert run.steers[0].count('I am Zoey, the Reader') == 1


def test_selected_role_cannot_bypass_tool_evidence(replay):
    run = replay(withhold_first=True)
    reply = run.rr.chat_agent(run.user_id, 'Reader', run.prompt_id, None, 'request-9')

    assert reply == 'Observed values: 10 and 20.'
    assert run.executed == [1, 2]
    assert run.rr._reuse_resteer_counts[(run.key, 1)] == 1
    assert any(run.rr._REUSE_NOT_COMPLETE_MARKER in s for s in run.steers)


def test_unresolved_role_returns_question_without_starting_replay(replay):
    run = replay()
    run.role_proxy.initiate_chat.side_effect = lambda *a, **k: run.role_chat.messages.append(
        {'name': 'assistant', 'content': 'Which role would you like?'})
    assert run.rr.chat_agent(run.user_id, 'hello', run.prompt_id, None, 'request-10') == (
        'Which role would you like?')
    run.create_main.assert_not_called()
    run.schedule.assert_not_called()
    assert run.rr.user_journey[run.key] == 'Roles'
    assert run.executed == []


def test_warm_run_starts_the_current_action_before_replay(replay, monkeypatch):
    """A cache hit must hand the replay loop a STARTED action.

    chat_agent's run-boundary clear resets every ActionState to ASSIGNED.  A
    cache miss starts action 1 inside create_agents_for_user; a cache hit
    never calls it, and the completion boundary then refuses
    ASSIGNED -> STATUS_VERIFICATION_REQUESTED, so the warm run could never
    finish an action.  Observed at the replay loop's door, not inferred from
    the final reply.
    """
    run = replay(42, 'cached')
    rr = run.rr
    seen = {}

    def door(*args, **kwargs):
        seen['state'] = rr.get_action_state(run.key, rr.user_tasks[run.key].current_action)
        seen['action'] = rr.user_tasks[run.key].current_action
        return 'ok'

    monkeypatch.setattr(rr, 'get_agent_response', door)
    assert rr.chat_agent(run.user_id, 'again', 42, None, 'request-11') == 'ok'
    assert seen == {'state': rr.ActionState.IN_PROGRESS, 'action': 1}
    run.create_main.assert_not_called()
