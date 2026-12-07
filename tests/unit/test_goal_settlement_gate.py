"""Every dispatched goal is settled by ONE gate — no dispatch style can skip it.

DEFECT (b), measured fleet-wide 2026-09-02 (Fetch-and-pull: central 94c0fd94,
desktop d47f4205; the same signature on .69): agent_daemon's speculative branch
ended in `continue`, skipping the completion gate for EVERY speculatively
dispatched goal. With speculation enabled — central and the appliance both —
no goal could ever complete, accrue a noop count, or auto-pause. Central sat at
~90 dispatches in 45 minutes with zero recipes, zero prompts, zero completions:
dispatching forever, accounting for nothing.

The gate is now extracted as _settle_dispatched_goal: DB-backed (re-reads the
goal, judges only spark_spent), so synchronous and speculative handoffs are
settled identically. These tests drive the REAL function with seam-fake goal
objects and assert the observable transitions:

    spark_spent > 0      -> completed (with completed_at, noop counter cleared)
    spark_spent == 0     -> noop counter increments; 5th noop auto-pauses
    continuous           -> never auto-completes, regardless of spark

Run:
  pytest tests/unit/test_goal_settlement_gate.py -v
"""

import os
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from datetime import datetime, timedelta  # noqa: E402
from unittest.mock import patch  # noqa: E402

from integrations.agent_engine.agent_daemon import _settle_dispatched_goal  # noqa: E402


class Goal:
    def __init__(self, spark=0, cfg=None, status='active'):
        self.id = 'g1'                 # the one pause routine writes by the row it holds
        self.goal_type = 'marketing'
        self.spark_spent = spark
        self.config_json = cfg or {}
        self.status = status

    def to_dict(self):
        return {'id': self.id, 'status': self.status, 'config': self.config_json}


class Db:
    """refresh and flush are no-op seams — the gate must still judge
    attribute state, and the pause routine's status write flushes."""

    def refresh(self, goal):
        pass

    def flush(self):
        pass


def test_real_spark_completes_the_goal():
    g = Goal(spark=7, cfg={'noop_dispatch_count': 3})
    _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'completed'
    assert 'completed_at' in g.config_json
    assert 'noop_dispatch_count' not in g.config_json, \
        'completion must clear the noop trail'


def test_zero_spark_counts_a_noop_not_a_completion():
    g = Goal(spark=0)
    _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'active', 'zero work must not complete a goal'
    assert g.config_json['noop_dispatch_count'] == 1


def test_the_fifth_consecutive_noop_auto_pauses():
    """The protection central needed: 90 dispatches with zero work should have
    been 5 dispatches and a pause with a reason."""
    g = Goal(spark=0)
    db = Db()
    for _ in range(5):
        _settle_dispatched_goal(db, g, 'g1')
    assert g.status == 'paused'
    assert 'pause_reason' in g.config_json
    assert g.config_json['noop_dispatch_count'] == 5


def test_a_continuous_goal_never_auto_completes():
    g = Goal(spark=100, cfg={'continuous': True})
    _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'active', 'continuous goals are never auto-completed'


def test_refresh_failure_still_settles_from_attributes():
    class BrokenDb:
        def refresh(self, goal):
            raise RuntimeError('db gone')

    g = Goal(spark=5)
    _settle_dispatched_goal(BrokenDb(), g, 'g1')
    assert g.status == 'completed', \
        'a refresh failure must degrade to the attribute read, not skip the gate'


# The speculative branch reaching this gate (defect (b)) is pinned by
# behaviour in tests/unit/test_speculative_turn_is_judged_by_its_reply.py:
# the real _tick settles a speculative turn whose reply is real, and takes
# the failure arm for one whose reply is a failure.  The structural check that
# stood here read a 'speculative-handoff' sentinel, the very value that let a
# failed fast turn complete its goal on central 2026-10-17.


def test_the_parallel_branch_reaches_the_gate():
    """The SAME defect, one branch earlier — measured on central 2026-09-03.

    _try_parallel_dispatch ran BEFORE the last_dispatched_at stamp and ended in
    `continue`, so a goal whose ledger has parallel subtasks skipped the stamp,
    the spark snapshot and the settlement gate on every tick. Central's three
    hive goals fanned out every 30s for two days while their rows still read
    last_dispatched_at=2026-09-01 21:05 and spark frozen — a flywheel that
    looked stopped precisely because it was spinning without accounting.

    Pinned structurally, like its speculative twin: the parallel attempt must
    sit AFTER the stamp, and nothing may `continue` between it and the gate."""
    import inspect
    import integrations.agent_engine.agent_daemon as ad
    src = inspect.getsource(ad.AgentDaemon._tick) if hasattr(ad, 'AgentDaemon') \
        else open(ad.__file__, encoding='utf-8').read()

    stamp = src.index('goal.last_dispatched_at = datetime.utcnow()')
    attempt = src.index('self._try_parallel_dispatch(')
    assert attempt > stamp, (
        '_try_parallel_dispatch runs before the last_dispatched_at stamp, so a '
        'parallel goal is dispatched without ever being recorded as dispatched')

    settle = src.index('_settle_dispatched_goal(db, goal, goal_key')
    assert settle > attempt, 'the settlement gate no longer follows the parallel branch'
    between = src[attempt:settle]
    assert 'parallel-handoff' in between, \
        'the handoff sentinel is gone — the fall-through fix was reverted'
    assert '\n                    continue' not in between, \
        'a continue crept back between the parallel handoff and settlement'


def test_a_parallel_handoff_does_not_also_dispatch_the_goal_prompt():
    """Fanning out subtasks and then ALSO dispatching the parent prompt would
    double-spend the goal. The direct dispatch must be gated on the shared
    handoff flag, not on the speculative flag alone."""
    import inspect
    import integrations.agent_engine.agent_daemon as ad
    src = inspect.getsource(ad.AgentDaemon._tick) if hasattr(ad, 'AgentDaemon') \
        else open(ad.__file__, encoding='utf-8').read()
    assert 'if not handed_off:' in src, \
        'the direct-dispatch guard no longer covers every handoff style'
    assert 'if not speculated:' not in src, \
        'the guard still reads the speculation-only flag, so a parallel ' \
        'handoff falls through and dispatches the parent prompt as well'


# ===================================================================
# Grounding: spark is a proxy, and it was satisfied before the work
# ===================================================================
#
# Measured on central 2026-09-02.  Two proxies both went true before the goal's
# work existed:
#   - spark_spent is a LIFETIME counter and the gate compared it to zero, so a
#     goal that ever spent spark passed forever (a4734e50 carried 101 from the
#     previous day).
#   - the distributed branch returns the submitted goal id the instant
#     submit_goal returns, so the gate ran before any work existed: a4734e50
#     was completed at 12:39:36, its task claimed at 12:43:46, finished ~12:47.
#
# The ledger is read only for a goal the dispatch handed to the hive
# (handed_to_hive=True); a turn that ran here is judged by its own spend
# (985c27dfc, item d).  So the ledger tests below pass handed_to_hive=True.


class _Coordinator:
    """Seam-fake for the distributed coordinator's own accounting."""

    def __init__(self, progress):
        self._progress = progress

    def get_goal_progress(self, goal_id):
        return self._progress


def _with_coordinator(progress):
    """Patch the coordinator the gate imports from .dispatch."""
    coord = _Coordinator(progress) if progress is not None else None
    return patch('integrations.agent_engine.dispatch._get_distributed_coordinator',
                 return_value=coord)


def test_lifetime_spark_alone_no_longer_completes_a_goal():
    """THE regression: 101 spark from yesterday, nothing spent this dispatch."""
    g = Goal(spark=101, cfg={'spark_at_dispatch': 101})
    _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'active'
    assert g.config_json['noop_dispatch_count'] == 1,         'a dispatch that spent nothing new is a noop, whatever the lifetime total'


def test_new_spend_completes_when_there_is_no_ledger_entry():
    """Purely local dispatch: no coordinator opinion, spend is the evidence."""
    g = Goal(spark=141, cfg={'spark_at_dispatch': 101})
    with _with_coordinator(None):
        _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'completed'
    assert g.config_json['completion_grounding'] == 'local_dispatch_spend'


def test_outstanding_ledger_tasks_block_completion_without_a_noop_strike():
    g = Goal(spark=141, cfg={'spark_at_dispatch': 101})
    with _with_coordinator({'total_tasks': 1, 'completed': 0}):
        _settle_dispatched_goal(Db(), g, 'g1', handed_to_hive=True)
    assert g.status == 'active', 'work in flight must not be reported complete'
    assert 'awaiting_verification_since' in g.config_json
    assert 'noop_dispatch_count' not in g.config_json,         'in-flight work must not collect noop strikes or it auto-pauses in 5 ticks'


def test_all_ledger_tasks_done_completes_and_records_the_grounding():
    g = Goal(spark=141, cfg={'spark_at_dispatch': 101,
                             'awaiting_verification_since': '2026-09-02T12:39:36'})
    with _with_coordinator({'total_tasks': 2, 'completed': 2}):
        _settle_dispatched_goal(Db(), g, 'g1', handed_to_hive=True)
    assert g.status == 'completed'
    assert g.config_json['completion_grounding'] == 'ledger_tasks_complete'
    assert 'awaiting_verification_since' not in g.config_json,         'completion must clear the waiting trail'


def test_waiting_forever_is_bounded_by_a_pause_with_its_own_reason():
    stale = (datetime.utcnow() - timedelta(seconds=3600)).isoformat()
    g = Goal(spark=141, cfg={'spark_at_dispatch': 101,
                             'awaiting_verification_since': stale})
    with _with_coordinator({'total_tasks': 1, 'completed': 0}):
        _settle_dispatched_goal(Db(), g, 'g1', handed_to_hive=True)
    assert g.status == 'paused'
    assert 'ledger never reported every task done' in g.config_json['pause_reason']


def test_an_unreadable_wait_timestamp_keeps_waiting_rather_than_pausing():
    """A clock or format problem must never be why a goal gets paused."""
    g = Goal(spark=141, cfg={'spark_at_dispatch': 101,
                             'awaiting_verification_since': 'not-a-timestamp'})
    with _with_coordinator({'total_tasks': 1, 'completed': 0}):
        _settle_dispatched_goal(Db(), g, 'g1', handed_to_hive=True)
    assert g.status == 'active'


def test_a_broken_coordinator_does_not_complete_or_block_the_goal():
    """No opinion from the ledger degrades to the spend test, not to a stall."""
    class Exploding:
        def get_goal_progress(self, goal_id):
            raise RuntimeError('redis gone')

    g = Goal(spark=141, cfg={'spark_at_dispatch': 101})
    with patch('integrations.agent_engine.dispatch._get_distributed_coordinator',
               return_value=Exploding()):
        _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'completed'
    assert g.config_json['completion_grounding'] == 'local_dispatch_spend'


def test_a_goal_dispatched_before_this_code_shipped_still_settles():
    """No spark_at_dispatch key: degrade to the old lifetime test, never block."""
    g = Goal(spark=7)
    with _with_coordinator(None):
        _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'completed'


def test_continuous_goals_are_still_never_auto_completed_even_when_grounded():
    g = Goal(spark=141, cfg={'continuous': True, 'spark_at_dispatch': 101})
    with _with_coordinator({'total_tasks': 1, 'completed': 1}):
        _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'active'


def test_a_goal_parked_during_its_dispatch_is_left_as_it_is():
    """#106: the create loop asked for help on a stuck action and parked the
    goal while the dispatch ran.  The gate must neither complete it (work
    nobody verified) nor overwrite its pause reason with a noop strike."""
    reason = 'Needs help: action 9 (Search prior threat patterns) could not be done'
    for spark in (141, 101):     # spent something this dispatch, and a noop
        g = Goal(spark=spark, status='paused',
                 cfg={'spark_at_dispatch': 101, 'pause_reason': reason,
                      'escalation': {'action_id': 9}})
        with _with_coordinator(None):
            _settle_dispatched_goal(Db(), g, 'g1')
        assert g.status == 'paused'
        assert g.config_json['pause_reason'] == reason
        assert 'completed_at' not in g.config_json
        assert 'noop_dispatch_count' not in g.config_json


def test_the_ticks_staged_config_does_not_erase_the_ask():
    """#106, the race: the tick staged config_json (spark_at_dispatch) before
    the dispatch, and the dispatch parked the goal with the ask in config.  The
    gate re-reads what is committed and carries over only its own key, so the
    ask and its reason survive the tick's flush."""
    committed = {'bootstrap_slug': 'gc', 'pause_reason': 'Needs help: action 9',
                 'escalation': {'action_id': 9}}

    class RacingDb:
        def refresh(self, goal, attribute_names=None):
            if attribute_names:          # what the create loop committed
                goal.config_json = dict(committed)
                goal.status = 'paused'

        def flush(self):
            pass

    g = Goal(spark=141, cfg={'bootstrap_slug': 'gc', 'spark_at_dispatch': 101})
    _settle_dispatched_goal(RacingDb(), g, 'g1')
    assert g.status == 'paused'
    assert g.config_json['escalation'] == {'action_id': 9}
    assert g.config_json['pause_reason'] == 'Needs help: action 9'
    assert g.config_json['spark_at_dispatch'] == 101
    assert 'completed_at' not in g.config_json


def test_a_refused_pause_is_not_logged_as_a_pause(caplog):
    """Minor from the review of fbc54ddd6: the gate logged AUTO-PAUSED even
    when the one pause routine refused the write; the goal was still
    active."""
    import logging
    from unittest.mock import patch
    from integrations.agent_engine.goal_manager import GoalManager
    g = Goal(spark=0, cfg={'noop_dispatch_count': 4})
    with patch.object(GoalManager, 'pause_goal',
                      return_value={'success': False, 'error': 'refused'}), \
            caplog.at_level(logging.INFO):
        _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'active'
    assert g.config_json['noop_dispatch_count'] == 5
    assert 'AUTO-PAUSED' not in caplog.text


# ── A remediation goal completes only when its loophole is gone ──────
#
# Measured on central 2026-11-02: 269 'Remediate Single Node' goals completed
# on about 4 spark each while central stayed one node; each completion let the
# next hourly re-seed in.  Spend shows the remediation ran, not that it worked.

_HEALTH = 'integrations.agent_engine.ip_service.IPService.get_loop_health'


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_health_kept_between_tests(monkeypatch):
    """The settle may read the daemon scan's last loop health; each test
    sees only the health it patches."""
    from integrations.agent_engine import goal_seeding
    monkeypatch.setattr(goal_seeding, '_loop_health_seen',
                        {'at': None, 'health': None}, raising=False)


def _remediation_goal(spark=4):
    return Goal(spark=spark, cfg={'mode': 'monitor', 'remediation': 'single_node',
                                  'spark_at_dispatch': 0})


def _health(*types, failed=()):
    return {'flywheel_loopholes': [
                {'type': t, 'severity': 'high', 'message': f'{t} still here'}
                for t in types],
            'failed_checks': list(failed)}


def test_a_remediation_whose_loophole_is_still_reported_pauses_not_completes():
    g = _remediation_goal()
    with patch(_HEALTH, return_value=_health('single_node', 'cold_start')):
        _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'paused', 'spend with the loophole still there is not done'
    assert 'completed_at' not in g.config_json
    assert g.config_json['pause_cause'] == 'remediation_open'
    assert "'single_node' is still reported" in g.config_json['pause_reason']
    assert g.config_json['paused_by'] == 'daemon'


def test_a_remediation_whose_loophole_is_gone_completes():
    g = _remediation_goal()
    with patch(_HEALTH, return_value=_health('cold_start')):   # another type only
        _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'completed'
    assert 'pause_cause' not in g.config_json


def test_a_loophole_missing_because_its_check_failed_is_not_done():
    """get_loop_health swallows each check's error, so a failed check reports
    nothing it measures: missing is not the same as fixed."""
    g = _remediation_goal()
    with patch(_HEALTH, return_value=_health(failed=['hivemind_agents'])):
        _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'paused'
    assert 'hivemind_agents not measured' in g.config_json['pause_reason']


def test_a_loophole_below_the_seeded_severity_does_not_hold_the_goal():
    """One severity rule (review of 6047bcf19, finding 2): seeding answers
    critical and high only, so a medium report of the same type (goal volume
    under 100) is not the loophole the goal was seeded for."""
    g = _remediation_goal()
    health = _health()
    health['flywheel_loopholes'].append(
        {'type': 'single_node', 'severity': 'medium',
         'message': 'Insufficient goal volume (40) — need 100+'})
    with patch(_HEALTH, return_value=health):
        _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'completed'


def test_a_hive_run_whose_loophole_is_still_there_pauses_not_completes():
    """The hive arm reaches the same test (review of 6047bcf19, finding 5:
    no test held it, and a mutant skipping it there survived)."""
    g = Goal(spark=9, cfg={'remediation': 'single_node', 'spark_at_dispatch': 4,
                           'spark_at_handoff': 4})
    with _with_coordinator({'total_tasks': 1, 'completed': 1}), \
            patch(_HEALTH, return_value=_health('single_node')):
        _settle_dispatched_goal(Db(), g, 'g1', handed_to_hive=True)
    assert g.status == 'paused'
    assert g.config_json['pause_cause'] == 'remediation_open'
    assert 'completed_at' not in g.config_json


def test_a_refused_remediation_pause_neither_completes_nor_logs_a_pause(caplog):
    import logging
    from integrations.agent_engine.goal_manager import GoalManager
    g = _remediation_goal()
    with patch(_HEALTH, return_value=_health('single_node')), \
            patch.object(GoalManager, 'pause_goal',
                         return_value={'success': False, 'error': 'refused'}), \
            caplog.at_level(logging.INFO):
        _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'active'
    assert 'completed_at' not in g.config_json
    assert 'PAUSED, not completed' not in caplog.text


def test_a_health_check_that_raises_is_not_done():
    g = _remediation_goal()
    with patch(_HEALTH, side_effect=RuntimeError('bridge gone')):
        _settle_dispatched_goal(Db(), g, 'g1')
    assert g.status == 'paused'
    assert 'could not run' in g.config_json['pause_reason']


def test_a_remediation_turn_that_spent_nothing_is_still_a_noop():
    g = _remediation_goal(spark=0)
    with patch(_HEALTH) as health:
        _settle_dispatched_goal(Db(), g, 'g1')
    health.assert_not_called()
    assert g.status == 'active' and g.config_json['noop_dispatch_count'] == 1


def test_a_goal_without_a_test_settles_as_before():
    g = Goal(spark=7)
    with patch(_HEALTH) as health:
        _settle_dispatched_goal(Db(), g, 'g1')
    health.assert_not_called()
    assert g.status == 'completed'


def test_loop_health_names_the_checks_that_failed():
    """The real get_loop_health with its sources down: every check that
    raised is listed, so a reader can tell 'not reported' from 'not checked'."""
    from integrations.agent_engine.ip_service import IPService

    def _down(*a, **k):
        raise RuntimeError('down')

    with patch('integrations.agent_engine.world_model_bridge.get_world_model_bridge',
               side_effect=_down), \
         patch('integrations.social.models.get_db', side_effect=_down):
        health = IPService.get_loop_health()
    assert {'world_model', 'agent_performance', 'ralt_propagation',
            'hivemind_agents'} <= set(health['failed_checks'])
    assert 'single_node' not in {l['type'] for l in health['flywheel_loopholes']}, \
        'with both of its checks down, single_node is not reported at all'
