"""Behavioural test for the error_advice cross-restart self_heal dedup
(2026-05-31, evidence-driven).

LIVE EVIDENCE: 50 active self_heal goals, only 6 distinct titles — 24×
"Self-heal: tts.probe (RuntimeError)", 20× "Self-heal: tts.install...",
accumulating since 2026-03-29, all created_by='error_advice'.  Root cause:
error_advice._try_agent_remediation gated ONLY on _should_emit's IN-MEMORY
throttle, which resets every process restart.  The goals persist in the DB, so
each Nunba relaunch re-created the same failure's goal → flood.

FIX: a DB-level dedup (mirroring self_healing_dispatcher._is_already_being_fixed)
— skip creation if an active self_heal goal already targets the same fingerprint.
These tests pin: no DB dup created when one exists; created when none exists.
"""
from __future__ import annotations

import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import core.error_advice as ea  # noqa: E402
from tests.unit.module_swap import swap_modules  # noqa: E402


class _DBCtx:
    """db_session() context manager stub returning a query-able fake db."""
    def __init__(self, existing_goals):
        self._db = MagicMock()
        self._db.query.return_value.filter.return_value.all.return_value = existing_goals

    def __enter__(self):
        return self._db

    def __exit__(self, *a):
        return False


def _run(existing_goals, context=None, category='tts.probe'):
    """Drive _try_agent_remediation with the throttle forced open + the DB
    returning `existing_goals`, and capture whether create_goal was called."""
    fake_gm = MagicMock()
    # Fake AgentGoal needs class-level status/goal_type so the filter-arg
    # expressions (AgentGoal.status == 'active') evaluate without AttributeError
    # — real SQLAlchemy Columns support ==; the query result itself is mocked.
    fake_models = SimpleNamespace(
        db_session=lambda: _DBCtx(existing_goals),
        AgentGoal=type('AgentGoal', (), {'status': MagicMock(), 'goal_type': MagicMock()}),
    )
    fake_gm_mod = SimpleNamespace(GoalManager=fake_gm)

    with patch.dict(sys.modules, {
        'integrations.agent_engine.goal_manager': fake_gm_mod,
        'integrations.social.models': fake_models,
    }):
        # Force the in-memory throttle OPEN so we exercise the DB path.
        with patch.object(ea, '_should_emit', return_value=True), \
             patch.object(ea, '_fingerprint', return_value='FP123'):
            try:
                exc = RuntimeError('tts probe failed')
                ea._try_agent_remediation(category, exc, context or {'subsystem': 'tts'}, 'high')
            except Exception:
                pass
    return fake_gm.create_goal


def test_skips_create_when_active_goal_has_same_fingerprint():
    existing = [SimpleNamespace(config_json={'fingerprint': 'FP123'})]
    create = _run(existing)
    assert not create.called, (
        "must NOT create a duplicate self_heal goal when an active goal "
        "already targets this fingerprint (cross-restart dedup)")


def test_creates_when_no_matching_fingerprint():
    existing = [SimpleNamespace(config_json={'fingerprint': 'OTHER'})]
    create = _run(existing)
    assert create.called, "must create when no active goal targets this fingerprint"


def test_creates_when_no_active_goals():
    create = _run([])
    assert create.called, "must create the first goal for a fresh fingerprint"


def test_dedup_survives_null_config_json():
    """A legacy goal with config_json=None must not crash the dedup scan."""
    existing = [SimpleNamespace(config_json=None),
                SimpleNamespace(config_json={'fingerprint': 'FP123'})]
    create = _run(existing)
    assert not create.called, "null config_json must be skipped, dup still caught"


# One open goal per failing part ------------------------------------------
#
# Owner 2026-12-06: "lots of heal TTS cards for same engine why".  Measured
# that day: two active "Self-heal: tts.probe (RuntimeError)" goals for one
# voice, filed 92 s apart on 12-05, because one voice failed in two wordings
# ("startup timeout (30.0s)", then "No module named 'soundfile'") and the
# check compared only the fingerprint (type + the message's first 120
# characters).  Each goal's agent asked the owner in its own words: 8 cards.
# An open goal whose category and context 'backend' match is the same part's.

def _goal(fingerprint, backend, category='tts.probe', exc_type='RuntimeError'):
    return SimpleNamespace(config_json={
        'fingerprint': fingerprint, 'category': category, 'exc_type': exc_type,
        'context': {'backend': backend, 'err_log_path': f'{backend}.err'}})


def test_skips_create_when_an_open_goal_targets_the_same_backend_in_other_words():
    create = _run([_goal('RuntimeError:kokoro: startup timeout (30.0s)', 'kokoro')],
                  context={'backend': 'kokoro'})
    assert not create.called, (
        "a second goal for the same voice's failure in other words is the duplicate "
        "the owner saw as repeated cards")


def test_creates_for_another_backend_in_the_same_category():
    create = _run([_goal('OTHER', 'piper')], context={'backend': 'kokoro'})
    assert create.called, "another voice's failure is its own work"


def test_creates_for_the_same_backend_in_another_category():
    create = _run([_goal('OTHER', 'kokoro', category='tts.install')],
                  context={'backend': 'kokoro'})
    assert create.called, "an install failure and a probe failure are different work"


def test_a_failure_naming_no_backend_is_matched_by_its_fingerprint_only():
    create = _run([_goal('OTHER', '')], context={'subsystem': 'tts'})
    assert create.called, "no backend on either side: only the fingerprint decides"


def test_creates_for_the_same_backend_failing_with_another_exception_type():
    """Review 12-06 (Critical): a paused RuntimeError goal for a voice must not
    swallow that voice's CapabilityNotInstalled, which capability_setup and
    gpu_worker raise on the owner's setup path; the dispatcher keys on
    exception type x part the same way."""
    create = _run([_goal('OTHER', 'kokoro', exc_type='CapabilityNotInstalled')],
                  context={'backend': 'kokoro'})
    assert create.called, "another exception type for the same voice is new work"


def test_the_goal_carries_the_exception_with_its_causes():
    """Owner 12-06: "agent heal piper is asking to choose files why".  The goal
    has no owner, so goal_files refuses it the .err sidecar; the cause (a
    worker's missing module) must be in the goal itself."""
    fake_gm = MagicMock()
    fake_models = SimpleNamespace(
        db_session=lambda: _DBCtx([]),
        AgentGoal=type('AgentGoal', (), {'status': MagicMock(), 'goal_type': MagicMock()}),
    )
    with swap_modules({
        'integrations.agent_engine.goal_manager': SimpleNamespace(GoalManager=fake_gm),
        'integrations.social.models': fake_models,
    }), patch.object(ea, '_should_emit', return_value=True):
        try:
            try:
                raise ModuleNotFoundError("No module named 'soundfile'")
            except ModuleNotFoundError as cause:
                raise RuntimeError('kokoro: kokoro worker startup failed') from cause
        except RuntimeError as exc:
            ea._try_agent_remediation('tts.probe', exc, {'backend': 'kokoro'}, 'high')
    config = fake_gm.create_goal.call_args.kwargs['config']
    assert "No module named 'soundfile'" in config['sample_traceback']
    assert 'kokoro worker startup failed' in config['sample_traceback']
    assert "No module named 'soundfile'" in fake_gm.create_goal.call_args.kwargs['description']


def test_the_goal_does_not_carry_another_failure_that_was_being_handled():
    """Review 12-06: tts_engine's fallback runs inside the first voice's
    except, so the fallback voice's error has the first voice's as its
    implicit context; printing it would file one voice's failure in
    another's goal (the misattribution of 12-05).  Only an explicit cause
    (raise ... from) is the goal's."""
    fake_gm = MagicMock()
    fake_models = SimpleNamespace(
        db_session=lambda: _DBCtx([]),
        AgentGoal=type('AgentGoal', (), {'status': MagicMock(), 'goal_type': MagicMock()}),
    )
    with swap_modules({
        'integrations.agent_engine.goal_manager': SimpleNamespace(GoalManager=fake_gm),
        'integrations.social.models': fake_models,
    }), patch.object(ea, '_should_emit', return_value=True):
        try:
            try:
                raise RuntimeError('f5_tts: startup timeout (30.0s)')
            except RuntimeError:
                raise RuntimeError('kokoro: kokoro worker startup failed')
        except RuntimeError as exc:
            ea._try_agent_remediation('tts.probe', exc, {'backend': 'kokoro'}, 'high')
    config = fake_gm.create_goal.call_args.kwargs['config']
    assert 'kokoro worker startup failed' in config['sample_traceback']
    assert 'f5_tts' not in config['sample_traceback']


def test_a_cause_raised_inside_another_except_does_not_bring_that_one_in():
    """Review 12-06 (nit): a cause raised while the first voice's except was
    open carries that failure as its own __context__; only the explicit
    cause links are the goal's."""
    fake_gm = MagicMock()
    fake_models = SimpleNamespace(
        db_session=lambda: _DBCtx([]),
        AgentGoal=type('AgentGoal', (), {'status': MagicMock(), 'goal_type': MagicMock()}),
    )
    with swap_modules({
        'integrations.agent_engine.goal_manager': SimpleNamespace(GoalManager=fake_gm),
        'integrations.social.models': fake_models,
    }), patch.object(ea, '_should_emit', return_value=True):
        try:
            raise RuntimeError('f5_tts: startup timeout (30.0s)')
        except RuntimeError:
            try:
                try:
                    raise ModuleNotFoundError("No module named 'soundfile'")
                except ModuleNotFoundError as cause:
                    raise RuntimeError('kokoro: kokoro worker startup failed') from cause
            except RuntimeError as exc:
                ea._try_agent_remediation('tts.probe', exc, {'backend': 'kokoro'}, 'high')
    tb = fake_gm.create_goal.call_args.kwargs['config']['sample_traceback']
    assert "No module named 'soundfile'" in tb and 'kokoro worker startup failed' in tb
    assert 'f5_tts' not in tb


def test_a_failure_in_another_language_files_its_own_goal():
    """Review 12-06 (minor): the dedup now keys on the language too, by the rule
    report_recovery closes by; a goal naming no language stays the voice's."""
    ja = SimpleNamespace(config_json={
        'fingerprint': 'OTHER', 'category': 'tts.probe', 'exc_type': 'RuntimeError',
        'context': {'backend': 'mms_tts', 'language': 'ja'}})
    assert _run([ja], context={'backend': 'mms_tts', 'language': 'ta'}).called
    assert not _run([ja], context={'backend': 'mms_tts', 'language': 'ja'}).called
    untagged = _goal('OTHER', 'mms_tts')
    assert not _run([untagged], context={'backend': 'mms_tts', 'language': 'ta'}).called
