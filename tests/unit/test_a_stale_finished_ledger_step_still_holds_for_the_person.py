"""A step the ledger finished long ago still waits for the person it asks.

#322 part A2, live 2026-12-03 07:25:44 IST, speech agent 95568353503.  REUSE
resumed ledger session 10202_95568353503_1795758222313 on purpose
(create_ledger_from_actions, resume_if_unfinished), and in that ledger
action_4 had been COMPLETED since 2026-11-27.  ActionState is the authority
for a step's run, and the state sync skips a terminal ledger task (the benign
divergence of #56), so the step ran again.  On the turn that carried the
child's reply the step asked her a new question.  Its hold,
mark_action_waiting_for_user, asked the ledger to block first; the ledger
refuses to block a COMPLETED task, so the wait was never taken, the reply
became the step's receipt, the completion boundary refused it (the open ask
was the turn's own), and the log read "Cannot advance action 4", four times.

Every caller of mark_action_waiting_for_user checks first that ActionState is
not terminal, so a terminal ledger task there is a stale copy.  The wait is
now taken on ActionState with the ask recorded, and one line says the ledger
copy is stale.  Every other refusal stays as it was.

A real ledger (SmartLedger, its JSON file in a temp folder), the real state
machine, and the real chat_agent with an autogen group chat; only the model
seats are scripted (the shape of
tests/unit/test_a_held_reuse_turn_keeps_the_step_waiting.py).

    python -m pytest tests/unit/test_a_stale_finished_ledger_step_still_holds_for_the_person.py --noconftest -q
"""
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask

ASK_TEXT = 'send_message_to_user: ask Arjun to say ball and wait for his attempt'
ASK_LINE = 'Arjun, can you say ball for me?'
ASK_AGAIN = 'Lovely try! Can you say ball once more for me?'
PRAISE = 'Well done Arjun, ball is just right.'
FINAL = 'Well done Arjun, see you tomorrow.'
DEFAULT = [{'model': 'free-model', 'api_key': 'k', 'base_url': 'http://127.0.0.1:9/v1'}]
USER_ID, PROMPT_ID = 'old_ledger_copy_turn', 63
KEY = f'{USER_ID}_{PROMPT_ID}'
SESSION = f'{KEY}_1795758222313'


def _actions():
    return [
        {'action': ASK_TEXT, 'action_id': 1, 'can_perform_without_user_input': 'no',
         'recipe': [{'steps': 'ask the child', 'tool_name': 'send_message_to_user'}]},
        {'action': 'praise Arjun for the attempt in the latest user message',
         'action_id': 2, 'can_perform_without_user_input': 'yes', 'recipe': []},
        {'action': 'say goodbye to Arjun', 'action_id': 3,
         'can_perform_without_user_input': 'yes', 'recipe': []},
    ]


def _file_ledger(folder, session=SESSION):
    """The session's ledger as the node keeps it: a SmartLedger whose JSON
    file lives in ``folder``."""
    from agent_ledger.core import SmartLedger, add_actions_to_ledger
    ledger = SmartLedger(str(PROMPT_ID), session, ledger_dir=str(folder))
    add_actions_to_ledger(ledger, _actions(), flow_id=0)
    ledger.save()
    return ledger


def _finish_in_an_earlier_run(ledger, aid=1):
    """The ledger's copy of the step is COMPLETED, as action_4's has been
    since 2026-11-27 in the resumed session."""
    from agent_ledger.core import TaskStatus
    task = ledger.tasks[f'action_{aid}']
    if task.status == TaskStatus.PENDING:
        assert task.start('the run of 2026-11-27')
    assert task.complete('Zoey', 'completed in the run of 2026-11-27')
    ledger.save()
    return task


# ---------------------------------------------------------------------------
# mark_action_waiting_for_user itself
# ---------------------------------------------------------------------------

# No 'stale' in the session's own name: the stale-copy line is told from the
# others by that word.
UNIT_KEY = 'old_ledger_copy_unit_77'


@pytest.fixture
def unit(monkeypatch, tmp_path):
    from hartos import lifecycle_hooks as L
    import core.cache_loaders as _cl
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / 'agent_data'
    monkeypatch.setattr(_cl, 'AGENT_DATA_DIR', str(folder))
    ledger = _file_ledger(folder, session=f'{UNIT_KEY}_1795758222313')
    L.clear_action_states(UNIT_KEY)
    L.register_ledger_for_session(UNIT_KEY, ledger)
    try:
        yield SimpleNamespace(L=L, ledger=ledger, folder=folder)
    finally:
        L._ledger_registry.pop(UNIT_KEY, None)
        L.clear_action_states(UNIT_KEY)


def _running(run, aid=1):
    """ActionState IN_PROGRESS through the real state machine (the sync
    starts the ledger task with it)."""
    from hartos.lifecycle_hooks import ActionState
    assert run.L.safe_set_state(UNIT_KEY, aid, ActionState.IN_PROGRESS, 'started')
    return run.ledger.tasks[f'action_{aid}']


def _wait(key=UNIT_KEY, aid=1, asked_in='request-1'):
    from hartos.lifecycle_hooks import mark_action_waiting_for_user
    return mark_action_waiting_for_user(
        key, aid, "waiting for the person's reply", flow=0, asked_in=asked_in,
        question=ASK_LINE)


def _stale_lines(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == 'hartos.lifecycle_hooks' and 'stale' in r.getMessage()]


def test_a_finished_ledger_copy_does_not_refuse_the_persons_wait(unit, caplog):
    from agent_ledger.core import SmartLedger, TaskStatus
    from hartos.lifecycle_hooks import ActionState
    caplog.set_level(logging.INFO, logger='hartos.lifecycle_hooks')
    _running(unit)
    task = _finish_in_an_earlier_run(unit.ledger)

    assert _wait() is True, 'the wait was refused because the ledger copy is finished'
    assert unit.L.get_action_state(UNIT_KEY, 1) == ActionState.PENDING
    ask = unit.L.ledger_open_ask(UNIT_KEY, 1, 0)
    assert ask and ask['request_id'] == 'request-1', ask
    # The ledger copy is left as it is: ActionState is the authority.
    assert task.status == TaskStatus.COMPLETED
    # The ask is on disk, so a restart still knows the person was asked.
    again = SmartLedger(str(PROMPT_ID), f'{UNIT_KEY}_1795758222313',
                        ledger_dir=str(unit.folder))
    saved = (again.tasks['action_1'].context or {}).get(unit.L.ASK_DELIVERED_KEY) or []
    assert [e.get('request_id') for e in saved if not e.get('answered')] == ['request-1']
    # One line names the action, the session and the ledger's status.
    lines = _stale_lines(caplog)
    assert len(lines) == 1, lines
    assert 'action_1' in lines[0] and UNIT_KEY in lines[0], lines[0]
    assert 'completed' in lines[0].lower(), lines[0]


def test_a_step_already_waiting_stays_waiting(unit):
    """A second hold of the same step (the receipt finder's, then the
    advance's, then the turn exit's) answers held, and opens no second ask."""
    from hartos.lifecycle_hooks import ActionState
    _running(unit)
    _finish_in_an_earlier_run(unit.ledger)
    assert _wait() is True
    assert _wait(asked_in='request-1') is True
    assert unit.L.get_action_state(UNIT_KEY, 1) == ActionState.PENDING
    asks = unit.L.ledger_open_ask(UNIT_KEY, 1, 0)
    assert asks['request_id'] == 'request-1'
    entries = unit.ledger.tasks['action_1'].context.get(unit.L.ASK_DELIVERED_KEY)
    assert len(entries) == 1, entries


def test_a_refused_pending_edge_still_reports_not_held(unit):
    """The answer is still safe_set_state's: a step never started (ASSIGNED,
    no edge to PENDING) is not reported as held."""
    from hartos.lifecycle_hooks import ActionState
    _finish_in_an_earlier_run(unit.ledger)
    assert unit.L.get_action_state(UNIT_KEY, 1) == ActionState.ASSIGNED
    assert _wait() is False
    assert unit.L.get_action_state(UNIT_KEY, 1) == ActionState.ASSIGNED


def test_no_ledger_still_refuses(unit):
    from hartos.lifecycle_hooks import ActionState
    other = 'old_ledger_copy_unit_none'
    unit.L.clear_action_states(other)
    try:
        assert unit.L.safe_set_state(other, 1, ActionState.IN_PROGRESS, 'started')
        assert _wait(key=other) is False
        assert unit.L.get_action_state(other, 1) == ActionState.IN_PROGRESS
        assert unit.L.ledger_open_ask(other, 1, 0) is None
    finally:
        unit.L.clear_action_states(other)


def test_a_paused_task_still_refuses_and_changes_nothing(unit, caplog):
    from agent_ledger.core import TaskStatus
    from hartos.lifecycle_hooks import ActionState
    caplog.set_level(logging.INFO, logger='hartos.lifecycle_hooks')
    task = _running(unit)
    assert task.pause('paused by the system')
    unit.ledger.save()

    assert _wait() is False
    assert unit.L.get_action_state(UNIT_KEY, 1) == ActionState.IN_PROGRESS
    assert task.status == TaskStatus.PAUSED
    assert unit.L.ledger_open_ask(UNIT_KEY, 1, 0) is None
    assert _stale_lines(caplog) == []


def test_a_failed_save_still_refuses(unit, monkeypatch):
    """The block's own save fails: the task is put back IN_PROGRESS, which
    is not terminal, so the refusal stands and nothing is recorded."""
    from agent_ledger.core import TaskStatus
    from hartos.lifecycle_hooks import ActionState
    task = _running(unit)
    monkeypatch.setattr(unit.ledger, 'save', Mock(return_value=False))

    assert _wait() is False
    assert unit.L.get_action_state(UNIT_KEY, 1) == ActionState.IN_PROGRESS
    assert task.status == TaskStatus.IN_PROGRESS
    assert unit.L.ledger_open_ask(UNIT_KEY, 1, 0) is None


def test_a_running_task_is_blocked_for_input_as_before(unit, caplog):
    from agent_ledger.core import TaskStatus
    from hartos.lifecycle_hooks import ActionState
    caplog.set_level(logging.INFO, logger='hartos.lifecycle_hooks')
    task = _running(unit)

    assert _wait() is True
    assert task.status == TaskStatus.BLOCKED
    assert task.blocked_reason == 'input_required'
    assert unit.L.get_action_state(UNIT_KEY, 1) == ActionState.PENDING
    assert unit.L.ledger_open_ask(UNIT_KEY, 1, 0)['request_id'] == 'request-1'
    assert unit.L.person_waits_on(UNIT_KEY, 1, 0) is True
    assert _stale_lines(caplog) == []


# ---------------------------------------------------------------------------
# The live shape, through chat_agent
# ---------------------------------------------------------------------------

class _Lines(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@pytest.fixture
def speech(monkeypatch, tmp_path):
    from autogen import Agent, ConversableAgent, GroupChat, GroupChatManager
    from hartos import reuse_recipe as rr
    from hartos import lifecycle_hooks
    from integrations.agent_engine import budget_gate

    monkeypatch.chdir(tmp_path)
    import core.cache_loaders as _cl
    folder = tmp_path / 'agent_data'
    monkeypatch.setattr(_cl, 'AGENT_DATA_DIR', str(folder))
    for name in ('user_agents', 'role_agents', 'user_journey', 'user_tasks',
                 'user_ledgers', 'recipes', 'agent_data', 'llm_call_track',
                 'request_id_list', 'recent_file_id', '_reuse_resteer_counts',
                 '_reuse_fab_pending', '_reuse_pending_counts', '_reuse_pending_reply'):
        monkeypatch.setattr(rr, name, {}, raising=False)
    monkeypatch.setattr(rr, 'config_list', list(DEFAULT))
    monkeypatch.setattr(rr, 'create_schedule', Mock())
    monkeypatch.setattr(rr, 'send_message_to_user1', Mock())
    monkeypatch.setattr(budget_gate, 'charge_goal_work_completed', Mock())
    monkeypatch.setattr(rr, 'get_role', Mock(return_value='Executor'))
    app = Flask(__name__)
    log = _Lines()
    app.logger.addHandler(log)
    context = app.app_context()
    context.push()

    # Every completion the boundary is asked to commit, by action.
    commits, real_commit = [], rr.commit_verified_action_completion

    def commit_spy(user_prompt, action_id, *args, **kwargs):
        commits.append(int(action_id))
        return real_commit(user_prompt, action_id, *args, **kwargs)
    monkeypatch.setattr(rr, 'commit_verified_action_completion', commit_spy)

    actions = _actions()
    state = {'turn': 'ask', 'sends': [], 'seen_reply': [], 'step1_rounds': 0}

    def agent(name, llm_config=False):
        return ConversableAgent(
            name, llm_config=llm_config, human_input_mode='NEVER',
            code_execution_config=False, max_consecutive_auto_reply=20)

    assistant, executor, verifier = map(agent, ('Assistant', 'Executor', 'StatusVerifier'))
    helper = agent('Helper', {'config_list': list(DEFAULT), 'cache_seed': None})
    user, instructor = agent('User'), agent('ChatInstructor')

    def send_message_to_user(text: str, expects_reply: bool) -> str:
        state['sends'].append(text)
        return 'Message sent successfully to user with request_id: r'

    executor.register_for_execution(name='send_message_to_user')(send_message_to_user)
    assistant._hart_core_tools = [
        ('send_message_to_user', 'Send a message to the user', send_message_to_user)]

    def ask(text, call_id):
        return {'content': '', 'tool_calls': [{
            'id': call_id, 'type': 'function',
            'function': {'name': 'send_message_to_user',
                         'arguments': json.dumps({'text': text,
                                                  'expects_reply': True})}}]}

    def assistant_reply(recipient, messages=None, sender=None, config=None):
        content = messages[-1].get('content') or ''
        if rr._REUSE_SYNTHESIS_ANSWER_SHAPE in content:
            return True, json.dumps({'message2userfinal': FINAL})
        aid = rr.user_tasks[KEY].current_action
        if aid == 1:
            state['step1_rounds'] += 1
            state['seen_reply'].append(any(
                rr._REUSE_REPLY_PREFACE in str(m.get('content') or '')
                for m in messages))
            if state['turn'] == 'ask' and ASK_LINE not in state['sends']:
                return True, ask(ASK_LINE, 'ask_0')
            if state['turn'] == 'reply_asks_again' and ASK_AGAIN not in state['sends']:
                return True, ask(ASK_AGAIN, 'ask_1')
            if state['turn'] == 'ask':
                return True, 'I asked Arjun to say ball and wait for his attempt.'
            return True, PRAISE
        if aid == 2:
            return True, 'Well done Arjun, ball is just right. Say ball once more!'
        return True, 'Bye Arjun, see you tomorrow.'

    def verdict_reply(recipient, messages=None, sender=None, config=None):
        aid = rr.user_tasks[KEY].current_action
        if aid == 1 and state['turn'] == 'ask':
            return True, json.dumps({'status': 'pending', 'action_id': 1,
                                     'message': "Awaiting the child's attempt",
                                     'can_perform_without_user_input': 'no'})
        # On the turn that asks again the verifier still says completed: the
        # live verdict for action 4 at 07:25:44.
        return True, json.dumps({'status': 'completed', 'action_id': aid})

    assistant.register_reply([Agent, None], assistant_reply)
    verifier.register_reply([Agent, None], verdict_reply)

    def select(last, group):
        if last in (user, instructor):
            return assistant
        if last is assistant:
            return executor if group.messages[-1].get('tool_calls') else verifier
        return verifier

    gc = GroupChat(agents=[assistant, helper, executor, verifier, user, instructor],
                   messages=[], max_round=10, speaker_selection_method=select,
                   allow_repeat_speaker=False)
    manager = GroupChatManager(gc, llm_config=False,
                               is_termination_msg=rr._reuse_group_terminate)
    agents = (assistant, user, gc, manager, helper, None,
              None, None, None, None, instructor, {})

    rr.user_tasks[KEY] = rr.Action(actions)
    rr.recipes[KEY] = {'actions': actions}
    lifecycle_hooks.clear_action_states(KEY)
    # The resumed session: its ledger file already says action_1 COMPLETED.
    ledger = _file_ledger(folder)
    _finish_in_an_earlier_run(ledger)
    rr.user_ledgers[KEY] = ledger
    lifecycle_hooks.register_ledger_for_session(KEY, ledger)
    rr.user_tasks[KEY].set_ledger(ledger)
    assert rr._start_reuse_action(KEY, 1, 'test start')
    monkeypatch.setattr(rr, 'create_agents_for_user', Mock(return_value=agents))
    rr.user_agents[KEY] = agents
    rr.user_journey[KEY] = 'UseBot'
    rr.llm_call_track[KEY] = {'count': 0, 'original_prompt': False}

    def turn(text, request_id, kind):
        state['turn'] = kind
        state['seen_reply'].clear()
        state['step1_rounds'] = 0
        return rr.chat_agent(USER_ID, text, PROMPT_ID, None, request_id)

    try:
        yield SimpleNamespace(rr=rr, L=lifecycle_hooks, state=state, ledger=ledger,
                              gc=gc, turn=turn, commits=commits, log=log.lines)
    finally:
        app.logger.removeHandler(log)
        lifecycle_hooks._ledger_registry.pop(KEY, None)
        lifecycle_hooks._groupchat_registry.pop(KEY, None)
        lifecycle_hooks.clear_action_states(KEY)
        context.pop()


def _cannot_advance(run):
    return [line for line in run.log if 'Cannot advance' in line]


def _asked(run):
    """Turn 1: the step the ledger finished long ago asks the child."""
    from agent_ledger.core import TaskStatus
    reply = run.turn('hi, I am ready', 'request-1', 'ask')
    assert run.state['sends'] == [ASK_LINE], run.state['sends']
    assert ASK_LINE in reply, reply
    assert (run.L.ledger_open_ask(KEY, 1, 0) or {}).get('request_id') == 'request-1'
    assert run.ledger.tasks['action_1'].status == TaskStatus.COMPLETED


def test_a_reply_that_is_asked_again_holds_the_step(speech):
    """The live turn: the child answers, the step reads her answer and asks
    her again, and the verifier says completed.  The step waits for her new
    answer; nothing is committed and nothing is refused."""
    from hartos.lifecycle_hooks import ActionState
    run = speech
    _asked(run)

    reply = run.turn('ba', 'request-2', 'reply_asks_again')

    assert run.state['sends'] == [ASK_LINE, ASK_AGAIN], run.state['sends']
    assert ASK_AGAIN in reply, reply
    assert 1 not in run.commits, (
        f'the reply that was asked again was committed as the receipt: {run.commits}')
    assert _cannot_advance(run) == [], _cannot_advance(run)
    assert run.L.get_action_state(KEY, 1) == ActionState.PENDING
    assert run.rr.user_tasks[KEY].current_action == 1
    # Her answer is the answer to the first question, and the new question
    # is the one her next message answers.
    assert run.L.recorded_answers(KEY, 1, 0) == ['ba']
    assert (run.L.ledger_open_ask(KEY, 1, 0) or {}).get('request_id') == 'request-2'


def test_the_answer_on_the_turn_after_commits_the_step(speech):
    from hartos.lifecycle_hooks import ActionState
    run = speech
    _asked(run)
    run.turn('ba', 'request-2', 'reply_asks_again')

    reply = run.turn('ball', 'request-3', 'reply')

    assert run.commits and run.commits[0] == 1, run.commits
    assert _cannot_advance(run) == [], _cannot_advance(run)
    assert run.L.recorded_answers(KEY, 1, 0) == ['ba', 'ball']
    assert run.L.get_action_state(KEY, 1) == ActionState.TERMINATED
    assert run.rr.user_tasks[KEY].current_action > 1
    assert run.state['sends'] == [ASK_LINE, ASK_AGAIN], 'the child was asked again'
    assert ASK_AGAIN not in reply and ASK_LINE not in reply, reply


def test_the_persons_reply_on_the_next_turn_is_the_steps_answer(speech):
    """hartos-84's live shape: the ledger task is terminal, the step's ask is
    open, and the person replies on the next turn.  Her reply is recorded as
    that step's answer, read against its question once, and the step is not
    walked again from the start nor asked again."""
    from hartos.lifecycle_hooks import ActionState
    run = speech
    _asked(run)

    reply = run.turn('ball', 'request-2', 'reply')

    assert run.L.recorded_answers(KEY, 1, 0) == ['ball']
    assert run.commits and run.commits[0] == 1, run.commits
    assert run.L.get_action_state(KEY, 1) == ActionState.TERMINATED
    assert run.rr.user_tasks[KEY].current_action > 1
    # Read once, as her answer to the open question: not a fresh walk of it.
    assert run.state['step1_rounds'] == 1, run.state['step1_rounds']
    assert run.state['seen_reply'] == [True], run.state['seen_reply']
    assert run.state['sends'] == [ASK_LINE], 'the child was asked again'
    assert ASK_LINE not in reply, reply
    assert _cannot_advance(run) == [], _cannot_advance(run)
