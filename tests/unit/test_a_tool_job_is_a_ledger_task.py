"""A job a tool leaves running is a task in the agent+person ledger, and its
completion tells the person (#186).

THE OWNER, 12-08: "the agent ledger which has a graph per agent-userpersona
session shd be leveraged to understand what's processing whether it's async or
sync, the time it takes and queueing, async task completion notification all
canonicalised to framework rather than bespoke implementation", and "a
presynthesised song can trigger a notification (existing firebase notif) and on
click could show the user I have this song ready for you ... as a general
mechanism for any agent to give a async response where user request is
fulfilled later".

WHAT WAS MISSING (read 12-08)
  * A tool that cannot finish in the turn answers {"status": "pending",
    "task_id", "poll_tool"} (media_agent.generate_media: ACE-Step's
    /release_task only enqueues a song).  Nothing recorded the job and nothing
    collected it, so the song was made for nobody.
  * A REUSE turn read nothing of the ledger but the step's open ask.

THE RULE
  * At the one tool-result boundary (hartos.helper's patched executor pair) a
    pending answer becomes a ledger task DELEGATED to the tool, naming the
    step that called it (lifecycle_hooks.record_tool_job).  Neither the step's
    child list nor parent_task_id holds it: the ledger reads both as "wait for
    this child", and the conversation must not wait for a song.
  * The daemon tick asks each job's own poll tool (settle_tool_jobs: a status
    read, no LLM).  A finished job completes through the ledger's delegation
    edge (complete_delegation); a failed one fails; one out of reach waits.
  * That completion (the ledger's task_completed event, emitted once the
    write commits) sends the existing notification (NotificationService row
    + Firebase push with the phone contract's prompt_id), and the bell row's
    deeplink opens that agent's chat.
  * The person's next REUSE turn carries the finished job from the ledger
    beside their words, once (ready_tool_jobs); the model decides what to do
    with it.

Real SmartLedger (JSON in a temp folder), real state machine, the real patched
autogen executor, real NotificationService on the in-memory social DB;
Firebase is recorded at core.fcm_sync.send_fcm_push (the pushes fixture of
test_central_asks_reach_the_person.py).

    python -m pytest tests/unit/test_a_tool_job_is_a_ledger_task.py -q
"""
import asyncio
import json
import os
import sys
from types import SimpleNamespace
from unittest import mock

os.environ['HEVOLVE_DB_PATH'] = ':memory:'

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from integrations.social.models import Notification, db_session  # noqa: E402
from tests.unit.test_central_asks_reach_the_person import (  # noqa: E402,F401
    _person, _settle, pushes)

USER_ID, PROMPT_ID = '186001', 1861
KEY = f'{USER_ID}_{PROMPT_ID}'
JOB = 'acestep_7f3a'
PENDING = json.dumps({'status': 'pending', 'output_modality': 'audio_music',
                      'task_id': JOB, 'poll_tool': 'check_media_status',
                      'message': 'Music generation started.'})
SONG = {'type': 'audio', 'url': '/media/compositions/sea.wav'}
SONG_CALL = '{"context": "a song about the sea"}'

#: What the job's poll tool answers next.
_ANSWERS = [{'status': 'processing', 'progress': 40}]


def generate_media(context: str) -> str:
    """A tool that leaves its job running, as media_agent.generate_media does
    for a song."""
    return PENDING


def check_media_status(task_id: str) -> str:
    """The job's own poll tool, answering in media_agent's shape."""
    return json.dumps(dict(_ANSWERS[0], task_id=task_id))


@pytest.fixture
def session(monkeypatch, tmp_path):
    """The person's session with this agent: its ledger registered (a real
    SmartLedger, its JSON file in a temp folder), step 1 running through the
    real state machine, and the turn's user and prompt on the thread, as
    /chat sets them."""
    from agent_ledger.core import SmartLedger, add_actions_to_ledger
    from hartos import lifecycle_hooks as L
    from hartos.threadlocal import thread_local_data
    import core.cache_loaders as _cl
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / 'agent_data'
    monkeypatch.setattr(_cl, 'AGENT_DATA_DIR', str(folder))
    ledger = SmartLedger(str(PROMPT_ID), f'{KEY}_1796000000000',
                         ledger_dir=str(folder))
    add_actions_to_ledger(ledger, [{
        'action': 'sing the person a song about the sea', 'action_id': 1,
        'can_perform_without_user_input': 'yes', 'recipe': []}], flow_id=0)
    ledger.save()
    L.clear_action_states(KEY)
    L.register_ledger_for_session(KEY, ledger)
    assert L.safe_set_state(KEY, 1, L.ActionState.IN_PROGRESS, 'started')
    thread_local_data.set_user_id(USER_ID)
    thread_local_data.set_prompt_id(PROMPT_ID)
    _ANSWERS[:] = [{'status': 'processing', 'progress': 40}]
    try:
        yield SimpleNamespace(L=L, ledger=ledger, folder=folder)
    finally:
        thread_local_data.set_user_id(None)
        thread_local_data.set_prompt_id(None)
        L._ledger_registry.pop(KEY, None)
        L.clear_action_states(KEY)


@pytest.fixture()
def executor():
    """The patched autogen executor (hartos.helper.force_apply_autogen_json_fix),
    the path every model tool call takes; restored afterwards."""
    from autogen.agentchat.conversable_agent import ConversableAgent
    from hartos.helper import force_apply_autogen_json_fix
    original = (ConversableAgent.execute_function,
                ConversableAgent.a_execute_function)
    assert force_apply_autogen_json_fix()
    yield ConversableAgent
    (ConversableAgent.execute_function,
     ConversableAgent.a_execute_function) = original


def _executed(agent_cls, name, arguments, run_async=False):
    """One model call named ``name``, run by an agent holding both media
    tools; returns the reply the model reads."""
    asker = agent_cls('asker', llm_config=False, human_input_mode='NEVER')
    runner = agent_cls('runner', llm_config=False, human_input_mode='NEVER')
    tools = {'generate_media': generate_media,
             'check_media_status': check_media_status}
    runner.register_function({n: runner._wrap_function(f) for n, f in tools.items()})
    asker.send({'role': 'assistant', 'content': None,
                'tool_calls': [{'id': 'c1', 'type': 'function',
                                'function': {'name': name, 'arguments': arguments}}]},
               runner, request_reply=False, silent=True)
    if run_async:
        _, reply = asyncio.run(runner.a_generate_tool_calls_reply(sender=asker))
    else:
        _, reply = runner.generate_tool_calls_reply(sender=asker)
    return reply['tool_responses'][0]['content']


def _jobs(ledger):
    return [t for t in ledger.tasks.values() if (t.context or {}).get('tool_job')]


# ---------------------------------------------------------------------------
# A pending answer at the tool boundary is a ledger task
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('run_async', [False, True], ids=['sync', 'async'])
def test_a_pending_answer_is_a_task_delegated_to_its_tool_under_the_step(
        session, executor, run_async):
    from agent_ledger.core import SmartLedger, TaskStatus
    reply = _executed(executor, 'generate_media', SONG_CALL, run_async)
    assert reply == PENDING, 'the model reads the tool answer unchanged'
    jobs = _jobs(session.ledger)
    assert len(jobs) == 1, 'the job the tool left running is not in the ledger'
    job = jobs[0]
    assert job.status == TaskStatus.DELEGATED
    assert job.delegated_to == 'generate_media'
    assert job.context['tool_job']['job_id'] == JOB
    assert job.context['tool_job']['poll_tool'] == 'check_media_status'
    assert job.context['tool_job']['step'] == 'action_1', 'the step that called the tool'
    step = session.ledger.tasks['action_1']
    assert job.task_id not in step.child_task_ids, 'the step must not wait for it'
    assert job.parent_task_id is None, (
        '_check_and_unblock_parent would wait for it under its step')
    assert step.status == TaskStatus.IN_PROGRESS
    again = SmartLedger(str(PROMPT_ID), session.ledger.session_id,
                        ledger_dir=str(session.folder))
    assert [t.status for t in _jobs(again)] == [TaskStatus.DELEGATED], (
        'a restart still knows the job')


def test_the_same_job_answered_twice_is_one_task(session, executor):
    for _ in range(2):
        _executed(executor, 'generate_media', SONG_CALL)
    assert len(_jobs(session.ledger)) == 1


def test_an_answer_that_names_no_job_records_nothing(session, executor):
    _executed(executor, 'check_media_status', json.dumps({'task_id': JOB}))
    assert _jobs(session.ledger) == []


# ---------------------------------------------------------------------------
# The daemon tick collects it; the ledger's completion tells the person
# ---------------------------------------------------------------------------

def test_a_job_still_running_stays_with_its_tool_and_nobody_is_told(
        session, executor, pushes):
    from agent_ledger.core import TaskStatus
    _person(USER_ID)
    _executed(executor, 'generate_media', SONG_CALL)
    assert session.L.settle_tool_jobs() == 0
    assert [t.status for t in _jobs(session.ledger)] == [TaskStatus.DELEGATED]
    _settle()
    assert pushes == []


def test_a_finished_job_completes_through_the_ledger_and_the_person_is_told(
        session, executor, pushes):
    from agent_ledger.core import TaskStatus
    _person(USER_ID)
    _executed(executor, 'generate_media', SONG_CALL)
    _ANSWERS[:] = [{'status': 'completed', 'progress': 100, 'results': [SONG]}]
    assert session.L.settle_tool_jobs() == 1
    job = _jobs(session.ledger)[0]
    assert job.status == TaskStatus.COMPLETED
    assert job.result['results'] == [SONG], "the poll tool's answer is the result"
    assert [e['data']['task_id']
            for e in session.ledger.get_events('task_completed')] == [job.task_id]
    assert session.ledger.tasks['action_1'].status == TaskStatus.IN_PROGRESS, (
        'the step goes on as it was')
    _settle()
    assert len(pushes) == 1, pushes
    user, _title, _body, data = pushes[0]
    assert user == USER_ID
    assert data.get('prompt_id') == str(PROMPT_ID), "the phone opens this agent's chat"
    with db_session(commit=False) as db:
        messages = [json.loads(row.message) for row in
                    db.query(Notification).filter_by(user_id=USER_ID).all()]
    assert [m.get('deeplink') for m in messages] == [
        f'/social/agent/{PROMPT_ID}/chat?prompt_id={PROMPT_ID}'], messages
    assert session.L.settle_tool_jobs() == 0, 'collected once'
    _settle()
    assert len(pushes) == 1


def test_the_person_is_told_once_with_the_installed_apps_notification_class(
        session, executor, pushes, monkeypatch, caplog):
    """The app's Notification is hevolve-database's sql.models one, which has
    no TITLES (only _models_local's has): the title was read off it, so the
    job completed and nobody was told (seen 22 Dec, rv336's reader run)."""
    import integrations.social.models as models
    # Before the swap: it binds Notification when it is first imported.
    import integrations.social.services  # noqa: F401
    monkeypatch.setattr(models, 'Notification', type('Notification', (), {}))
    _person(USER_ID)
    _executed(executor, 'generate_media', SONG_CALL)
    _ANSWERS[:] = [{'status': 'completed', 'progress': 100, 'results': [SONG]}]
    with caplog.at_level('WARNING'):
        assert session.L.settle_tool_jobs() == 1
        assert session.L.settle_tool_jobs() == 0
    _settle()
    assert [(p[0], p[1]) for p in pushes] == [(USER_ID, 'Ready for you')], pushes
    assert '[TOOL-JOB]' not in caplog.text


def test_a_job_whose_person_cannot_be_told_is_logged_as_done(
        session, executor, pushes, monkeypatch, caplog):
    """The job did settle: the log must not say it could not be."""
    from agent_ledger.core import TaskStatus

    def fails(*_a, **_k):
        raise RuntimeError('no database')
    monkeypatch.setattr(session.L, '_tell_the_person_a_tool_job_is_ready', fails)
    _executed(executor, 'generate_media', SONG_CALL)
    _ANSWERS[:] = [{'status': 'completed', 'progress': 100, 'results': [SONG]}]
    with caplog.at_level('WARNING'):
        assert session.L.settle_tool_jobs() == 1
    assert _jobs(session.ledger)[0].status == TaskStatus.COMPLETED
    assert 'is done, but its person was not told' in caplog.text
    assert 'could not be settled' not in caplog.text


def test_a_failed_job_fails_its_task_and_nobody_is_told(session, executor, pushes):
    from agent_ledger.core import TaskStatus
    _person(USER_ID)
    _executed(executor, 'generate_media', SONG_CALL)
    _ANSWERS[:] = [{'status': 'error', 'error': 'acestep reported failure'}]
    assert session.L.settle_tool_jobs() == 1
    job = _jobs(session.ledger)[0]
    assert job.status == TaskStatus.FAILED
    assert 'acestep reported failure' in (job.error_message or '')
    _settle()
    assert pushes == []


def _agent_account_turn(session, agent_id, owner_id):
    """The turn runs as an agent account (a goal or daemon turn), owned by
    ``owner_id`` or by nobody; the ledger is this session's."""
    from integrations.social.models import User
    from hartos.threadlocal import thread_local_data
    with db_session() as db:
        if not db.query(User).filter_by(id=agent_id).first():
            db.add(User(id=agent_id, username=f'a{agent_id}',
                        display_name=f'A {agent_id}', user_type='agent',
                        owner_id=owner_id, api_token=f'tok-{agent_id}'))
    session.L.register_ledger_for_session(f'{agent_id}_{PROMPT_ID}',
                                          session.ledger)
    thread_local_data.set_user_id(agent_id)


@pytest.mark.parametrize('owner', [USER_ID, None], ids=['owned', 'unowned'])
def test_a_job_an_agent_account_started_tells_the_person_who_owns_it(
        session, executor, pushes, owner):
    _person(USER_ID)
    agent_id = f'agent186{owner or "x"}'
    _agent_account_turn(session, agent_id, owner)
    try:
        _executed(executor, 'generate_media', SONG_CALL)
        _ANSWERS[:] = [{'status': 'completed', 'progress': 100, 'results': [SONG]}]
        assert session.L.settle_tool_jobs() == 1
        _settle()
        assert [p[0] for p in pushes] == ([USER_ID] if owner else []), (
            'an agent account is nobody to tell; its owner is')
        with db_session(commit=False) as db:
            assert db.query(Notification).filter_by(user_id=agent_id).count() == 0
    finally:
        session.L._ledger_registry.pop(f'{agent_id}_{PROMPT_ID}', None)


def test_a_composer_out_of_reach_leaves_the_job_waiting(session, executor):
    from agent_ledger.core import TaskStatus
    _executed(executor, 'generate_media', SONG_CALL)
    _ANSWERS[:] = [{'status': 'error', 'error': 'connection refused',
                    'unreachable': True}]
    assert session.L.settle_tool_jobs() == 0
    assert [t.status for t in _jobs(session.ledger)] == [TaskStatus.DELEGATED]


# ---------------------------------------------------------------------------
# The person's next REUSE turn reads it from the ledger
# ---------------------------------------------------------------------------

class _FakeTask:
    current_action = 1
    evidence_seen_call_ids = set()

    def get_action(self, idx):
        return {'action': 'sing the person a song about the sea'}


def _seed(monkeypatch, words, request_id='1796000001234'):
    """The REUSE turn's opening message, built as
    test_a_voiced_reuse_turn_is_told_how_to_sing builds it (a text turn)."""
    from hartos import reuse_recipe
    from hartos.threadlocal import thread_local_data
    monkeypatch.setitem(reuse_recipe.user_tasks, KEY, _FakeTask())
    monkeypatch.setitem(reuse_recipe.recipes, KEY, {'actions': [{'recipe': [
        {'steps': 'send the reply', 'tool_name': 'send_message_to_user'}]}]})
    monkeypatch.setitem(reuse_recipe.request_id_list, KEY, request_id)
    monkeypatch.setattr(reuse_recipe, 'current_app',
                        SimpleNamespace(logger=mock.MagicMock()))
    monkeypatch.setattr(reuse_recipe, '_reuse_voice_window', lambda up, rid: '')
    monkeypatch.setattr(reuse_recipe, 'get_action_user_details', mock.MagicMock(
        return_value=('details', 'user has not performed any actions yet.')))
    thread_local_data.set_turn_voice(None)
    return reuse_recipe._reuse_seed_message(KEY, words)


def test_the_persons_next_turn_carries_the_finished_job_once(
        session, executor, pushes, monkeypatch):
    _person(USER_ID)
    _executed(executor, 'generate_media', SONG_CALL)
    _ANSWERS[:] = [{'status': 'completed', 'progress': 100, 'results': [SONG]}]
    assert session.L.settle_tool_jobs() == 1
    seed = _seed(monkeypatch, 'hello again')
    assert SONG['url'] in seed, 'the turn does not see the finished job'
    assert seed.index('hello again') < seed.index(SONG['url']), (
        "it rides after the person's words, as the camera window does")
    assert SONG['url'] not in _seed(monkeypatch, 'and again'), 'handed to one turn only'


def test_a_daemon_turn_does_not_take_the_persons_finished_job(
        session, executor, pushes, monkeypatch):
    _person(USER_ID)
    _executed(executor, 'generate_media', SONG_CALL)
    _ANSWERS[:] = [{'status': 'completed', 'progress': 100, 'results': [SONG]}]
    assert session.L.settle_tool_jobs() == 1
    assert SONG['url'] not in _seed(monkeypatch, 'goal step', request_id='daemon_77')
    assert SONG['url'] in _seed(monkeypatch, 'hello again'), (
        "the person's own turn still gets it")


def test_a_turn_with_no_finished_job_is_seeded_as_before(session, monkeypatch):
    from hartos import reuse_recipe
    seed = _seed(monkeypatch, 'hello again')
    assert seed == reuse_recipe._build_reuse_action_message(
        KEY, 1, user_words='hello again')
