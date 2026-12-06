"""An unreadable prospect store, or a prospect time the journey cannot read,
says why.

Owner rule (07-15): "no exceptions shd be gulped silently".  A catch may stay
so the work goes on, but it says why:
- an expected miss logs a debug line;
- an unexpected failure logs a warning that carries the traceback, paced by
  core.failure_log_pace when the step repeats.

hartos-c9's pass over the older catches of its outreach lane (#382) found
these silent since March 2026:

- outreach_crm_tools._load_prospects: no store yet, the state of every node
  before its first prospect: debug.  A store that cannot be read: a warning,
  paced, since every outreach tool call, follow-up check and journey tick
  loads the store.  It is read as empty, so the next save writes over it;
  after a good read its next failure is logged in full again.
- outreach_crm_tools._save_prospects, the check before an empty save: no
  store yet: debug.  A store that cannot be read: a warning, not paced,
  since the empty store is then written over it, so each one is a store
  written over.
- journey_engine.JourneyEngine.tick, the stale check: a last activity it
  cannot read as a time.  Every writer stores a naive UTC ISO time, so one
  that cannot be read came from elsewhere: a warning, paced under one key
  for the whole walk, since every tick walks every prospect.

Each fallback stays as it was; the tests check that too.

Real: each function.  Faked: the store's file (the test's own folder) and
the pacing state (reset per test).

    python -m pytest tests/unit/test_an_unreadable_prospect_store_says_why.py -q
"""
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

EMPTY = {'prospects': {}, 'sequences': {}, 'sent_log': []}
CUT_OFF = '{"prospects": {"p1": {"company": "Clinic", '   # a write cut off midway
QUIET = {'actions': 0, 'transitions': 0, 'followups_sent': 0}


def _said(caplog, logger_name, level):
    return [r for r in caplog.records
            if r.name == logger_name and r.levelno == level]


def _messages(caplog):
    return [r.getMessage() for r in caplog.records][-10:]


@pytest.fixture
def fresh_pace(monkeypatch):
    """No failure is being paced when the test starts."""
    from core import failure_log_pace
    monkeypatch.setattr(failure_log_pace, '_failing', {})


@pytest.fixture
def store(monkeypatch, tmp_path):
    """The prospect store's file, in the test's own folder (not written yet)."""
    from integrations.agent_engine import outreach_crm_tools
    path = tmp_path / 'outreach_prospects.json'
    monkeypatch.setattr(outreach_crm_tools, '_PROSPECT_FILE', str(path))
    return path


# 1. Loading the store ---------------------------------------------------------

def test_no_prospect_store_yet_is_said_at_debug_and_reads_as_empty(store, caplog):
    from integrations.agent_engine import outreach_crm_tools as crm
    caplog.set_level(logging.DEBUG, logger=crm.logger.name)
    assert crm._load_prospects() == EMPTY
    said = _said(caplog, crm.logger.name, logging.DEBUG)
    assert len(said) == 1, _messages(caplog)
    assert str(store) in said[0].getMessage()
    assert _said(caplog, crm.logger.name, logging.WARNING) == []


def test_an_unreadable_prospect_store_warns_once_with_its_traceback_and_reads_as_empty(
        store, caplog, fresh_pace):
    from integrations.agent_engine import outreach_crm_tools as crm
    store.write_text(CUT_OFF, encoding='utf-8')
    with caplog.at_level(logging.WARNING, logger=crm.logger.name):
        assert crm._load_prospects() == EMPTY
        assert crm._load_prospects() == EMPTY
    said = _said(caplog, crm.logger.name, logging.WARNING)
    assert len(said) == 1, _messages(caplog)
    line = said[0].getMessage()
    assert str(store) in line and 'JSONDecodeError' in line, line
    assert 'the next save writes over it' in line, line
    assert said[0].exc_info


def test_a_prospect_store_that_reads_again_is_warned_in_full_at_its_next_failure(
        store, caplog, fresh_pace):
    from integrations.agent_engine import outreach_crm_tools as crm
    good = dict(EMPTY, prospects={'p1': {'company': 'Clinic'}})
    store.write_text(CUT_OFF, encoding='utf-8')
    with caplog.at_level(logging.WARNING, logger=crm.logger.name):
        assert crm._load_prospects() == EMPTY
        store.write_text(json.dumps(good), encoding='utf-8')
        assert crm._load_prospects() == good
        store.write_text(CUT_OFF, encoding='utf-8')
        assert crm._load_prospects() == EMPTY
    said = _said(caplog, crm.logger.name, logging.WARNING)
    assert len(said) == 2, _messages(caplog)
    assert all(r.exc_info for r in said), _messages(caplog)


# 2. The check before an empty save --------------------------------------------

def test_an_empty_save_with_no_store_yet_is_said_at_debug_and_written(store, caplog):
    from integrations.agent_engine import outreach_crm_tools as crm
    caplog.set_level(logging.DEBUG, logger=crm.logger.name)
    crm._save_prospects(dict(EMPTY))
    assert json.loads(store.read_text(encoding='utf-8')) == EMPTY
    said = _said(caplog, crm.logger.name, logging.DEBUG)
    assert len(said) == 1, _messages(caplog)
    assert str(store) in said[0].getMessage()
    assert _said(caplog, crm.logger.name, logging.WARNING) == []


def test_an_empty_save_over_an_unreadable_store_says_with_its_traceback_that_it_writes_over_it(
        store, caplog):
    from integrations.agent_engine import outreach_crm_tools as crm
    store.write_text(CUT_OFF, encoding='utf-8')
    with caplog.at_level(logging.WARNING, logger=crm.logger.name):
        crm._save_prospects(dict(EMPTY))
    # As before, and as the line says: the empty store is written over it.
    assert json.loads(store.read_text(encoding='utf-8')) == EMPTY
    said = _said(caplog, crm.logger.name, logging.WARNING)
    assert len(said) == 1, _messages(caplog)
    line = said[0].getMessage()
    assert str(store) in line and 'JSONDecodeError' in line, line
    assert 'the empty store is written over it' in line, line
    assert said[0].exc_info


def test_an_empty_save_over_a_store_with_prospects_is_still_refused(store, caplog):
    from integrations.agent_engine import outreach_crm_tools as crm
    held = dict(EMPTY, prospects={'p1': {'company': 'Clinic'}})
    store.write_text(json.dumps(held), encoding='utf-8')
    with caplog.at_level(logging.WARNING, logger=crm.logger.name):
        crm._save_prospects(dict(EMPTY))
    assert json.loads(store.read_text(encoding='utf-8')) == held
    said = _said(caplog, crm.logger.name, logging.WARNING)
    assert [r.getMessage() for r in said] == [
        '_save_prospects: refusing to overwrite 1 prospects with empty data']


# 3. The journey tick's stale check --------------------------------------------

def _engine():
    from integrations.agent_engine.journey_engine import JourneyEngine
    return JourneyEngine()


@pytest.mark.parametrize('field, bad, reason', [
    ('last_email_at', 'soon', 'ValueError'),                   # not a time at all
    ('updated_at', '2026-11-01T10:00:00+05:30', 'TypeError'),  # zoned; the tick's clock is not
])
def test_a_last_activity_the_tick_cannot_read_warns_with_its_traceback_and_the_tick_goes_on(
        caplog, fresh_pace, field, bad, reason):
    from integrations.agent_engine import journey_engine
    # 'won': the tick has no step for the stage, so only the stale check reads it.
    prospects = {'p1': {'company': 'Clinic', 'journey_stage': 'won', field: bad}}
    with caplog.at_level(logging.WARNING, logger=journey_engine.logger.name):
        assert _engine().tick(prospects) == QUIET
    said = _said(caplog, journey_engine.logger.name, logging.WARNING)
    assert len(said) == 1, _messages(caplog)
    line = said[0].getMessage()
    assert repr(bad) in line and "'Clinic'" in line and reason in line, line
    assert 'the stale check skips it' in line, line
    assert said[0].exc_info


def test_unreadable_last_activities_are_one_paced_line_across_prospects_and_ticks(
        caplog, fresh_pace):
    from integrations.agent_engine import journey_engine
    prospects = {
        'p1': {'company': 'Clinic', 'journey_stage': 'won', 'last_email_at': 'soon'},
        'p2': {'company': 'Salon', 'journey_stage': 'lost',
               'updated_at': '2026-11-01T10:00:00+05:30'},
    }
    engine = _engine()
    with caplog.at_level(logging.WARNING, logger=journey_engine.logger.name):
        assert engine.tick(prospects) == QUIET
        assert engine.tick(prospects) == QUIET
    said = _said(caplog, journey_engine.logger.name, logging.WARNING)
    assert len(said) == 1, _messages(caplog)


@pytest.mark.parametrize('suffix', ['', 'Z'])
def test_a_readable_stale_time_still_takes_the_stale_step(caplog, fresh_pace, suffix):
    """A 'contacted' prospect quiet for 30 days: the stale step runs, as
    before.  The stage has no actions and its alternate channels are email
    only, which the step skips, so nothing is sent."""
    from integrations.agent_engine import journey_engine
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    month_ago = (now - timedelta(days=30)).isoformat() + suffix
    prospects = {'p1': {'company': 'Clinic', 'journey_stage': 'contacted',
                        'last_email_at': month_ago}}
    with caplog.at_level(logging.WARNING, logger=journey_engine.logger.name):
        assert _engine().tick(prospects) == dict(QUIET, actions=1)
    assert _said(caplog, journey_engine.logger.name, logging.WARNING) == []
