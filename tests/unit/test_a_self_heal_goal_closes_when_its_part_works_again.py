"""A self-heal goal closes itself when the part it is about works again.

Owner, 2026-12-06, asked whether two duplicate heal goals could be archived by
hand: "Who will archive in our user's systems? find a solution which works at
scale as a product roadmap feature".  On the owner's desktop that day: 2 active
and ~30 paused 'Self-heal: tts.probe (RuntimeError)' goals, 58 open goals naming
a backend in all, the oldest from 04-27.  The daemon never resumes a paused
self_heal goal, and while one stays open it stands for its part (one goal per
part, core.error_advice), so nothing but a person ever closed them, and their
agents kept asking the owner for things.

core.error_advice files these goals (handle_exception); report_recovery is its
counterpart: a part that works again archives the open goals it filed for that
part, through GoalManager (the one writer of goal status, as
self_healing_dispatcher._archive_engine_outage_goals archives).  Nunba reports
every spoken line, with its language
(report_recovery throttles per voice and language and sweeps off-thread).

Real: GoalManager.create_goal / update_goal / update_goal_status, AgentGoal in
an in-memory database, error_advice._try_agent_remediation filing the goals.

    python -m pytest tests/unit/test_a_self_heal_goal_closes_when_its_part_works_again.py -q
"""
import os

os.environ.setdefault('HEVOLVE_DB_PATH', ':memory:')

from unittest.mock import patch  # noqa: E402

import pytest  # noqa: E402

from integrations.social.models import AgentGoal, Base, db_session, get_engine  # noqa: E402

import core.error_advice as ea  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_db():
    engine = get_engine()
    Base.metadata.create_all(engine)
    ea._RECOVERED.clear()
    yield
    ea._RECOVERED.clear()
    Base.metadata.drop_all(engine)


def _fail(backend, words, category='tts.probe', exc_type=RuntimeError, language=None):
    """File a goal the way a voice's failure does (handle_exception)."""
    context = {'backend': backend}
    if language:
        context['language'] = language
    with patch.object(ea, '_should_emit', return_value=True):
        try:
            raise exc_type(f'{backend}: {words}')
        except exc_type as exc:
            ea._try_agent_remediation(category, exc, context, 'high')


def _goals():
    """Each self_heal goal as (category, backend, status, archived_reason)."""
    with db_session(commit=False) as db:
        return [((g.config_json or {}).get('category'),
                 ((g.config_json or {}).get('context') or {}).get('backend'),
                 g.status, (g.config_json or {}).get('archived_reason'))
                for g in db.query(AgentGoal).filter(AgentGoal.goal_type == 'self_heal').all()]


def _pause_all():
    with db_session() as db:
        for g in db.query(AgentGoal).all():
            g.status = 'paused'


def test_a_voice_that_speaks_again_closes_its_open_goals():
    _fail('kokoro', 'startup timeout (30.0s)')
    _fail('kokoro', "No module named 'soundfile'", category='tts.install')
    _pause_all()                         # the daemon gave up on them
    assert ea.report_recovery('tts.', backend='kokoro') == 2
    goals = _goals()
    assert len(goals) == 2
    for _category, _backend, status, reason in goals:
        assert status == 'archived'
        assert reason and 'worked again' in reason


def test_another_voices_goals_stay_open():
    _fail('kokoro', 'startup timeout (30.0s)')
    _fail('piper', 'no voice for zh')
    assert ea.report_recovery('tts.', backend='piper') == 1
    states = {backend: status for _c, backend, status, _r in _goals()}
    assert states == {'kokoro': 'active', 'piper': 'archived'}


def test_a_goal_of_another_kind_of_part_stays_open():
    _fail('kokoro', 'worker died', category='subprocess.tool_load')
    assert ea.report_recovery('tts.', backend='kokoro') == 0
    assert [status for _c, _b, status, _r in _goals()] == ['active']


def test_a_part_that_keeps_working_sweeps_once_per_window():
    _fail('kokoro', 'startup timeout (30.0s)')
    assert ea.report_recovery('tts.', backend='kokoro') == 1
    _fail('kokoro', 'a new failure after it worked')       # a real new failure
    assert ea.report_recovery('tts.', backend='kokoro') == 0, (
        'the second report in the same window sweeps nothing')
    assert sorted(status for _c, _b, status, _r in _goals()) == ['active', 'archived']


def test_report_recovery_never_raises():
    with patch.object(ea, '_open_goals_for', side_effect=RuntimeError('db gone')):
        assert ea.report_recovery('tts.', backend='kokoro') == 0


def test_a_line_in_one_language_leaves_another_languages_failure_open():
    """Review 12-06: mms_tts held open goals for 'mms-tts-jpn load failed' and
    'mms-tts-kor requires uroman'; a Tamil line proves nothing about them."""
    _fail('mms_tts', 'mms-tts-jpn load failed', language='ja')
    _fail('mms_tts', 'mms-tts-tam load failed', language='ta')
    assert ea.report_recovery('tts.', backend='mms_tts', language='ta') == 1
    states = {status for _c, _b, status, _r in _goals()}
    assert states == {'active', 'archived'}
    with db_session(commit=False) as db:
        open_goal = db.query(AgentGoal).filter(AgentGoal.status == 'active').one()
        assert open_goal.config_json['context']['language'] == 'ja'


def test_a_goal_from_another_creator_is_left_alone():
    """Only the goals error_advice filed: the dispatcher and others keep theirs."""
    from integrations.agent_engine.goal_manager import GoalManager
    with db_session() as db:
        GoalManager.create_goal(
            db, goal_type='self_heal', title='Self-heal: other', description='x',
            config={'category': 'tts.probe', 'context': {'backend': 'kokoro'},
                    'exc_type': 'RuntimeError'},
            created_by='self_healing_dispatcher')
    assert ea.report_recovery('tts.', backend='kokoro') == 0
    assert [status for _c, _b, status, _r in _goals()] == ['active']


def test_a_report_in_the_background_does_not_wait_for_the_sweep():
    _fail('piper', 'no voice for zh')
    import threading
    done = threading.Event()
    real = ea._archive_recovered

    def sweep(*a):
        try:
            return real(*a)
        finally:
            done.set()
    with patch.object(ea, '_archive_recovered', side_effect=sweep):
        assert ea.report_recovery('tts.', backend='piper', background=True) == 0
        assert done.wait(10), 'the sweep never ran'
    assert [status for _c, _b, status, _r in _goals()] == ['archived']
