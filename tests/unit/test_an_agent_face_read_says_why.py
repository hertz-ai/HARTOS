"""An agent's face that cannot be read says why.

Owner rule (07-15): "no exceptions shd be gulped silently"; an expected miss
logs a debug line, an unexpected failure a warning with its traceback, paced
by core.failure_log_pace when the step repeats.

core.prompt_files.agent_face read the agent's record itself and returned
None on any OSError or ValueError, silently.  So a record that could not be
read made a turn speak as the avatar its client names, not the agent's own
face, and nothing said so (#172, hartos-c9's board NOTE of 2026-12-06T23:19Z).
It now reads through _agent_record, the one reader of an agent's record,
which says why there is none.

Real: agent_face, _agent_record, failure_log_pace, avatar_id_from.
Faked: the prompts folder (tmp_path).

    python -m pytest tests/unit/test_an_agent_face_read_says_why.py -q
"""
from __future__ import annotations

import json
import logging
import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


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


def test_an_agents_own_face_is_read_from_its_record(tmp_path):
    from core import prompt_files
    (tmp_path / '1801.json').write_text(
        json.dumps({'name': 'Einstein', 'teacher_avatar_id': 2081}), encoding='utf-8')
    assert prompt_files.agent_face(str(tmp_path), '1801') == 2081
    assert prompt_files.agent_face(str(tmp_path), 1801) == 2081


def test_no_record_on_this_node_is_said_at_debug(tmp_path, caplog, fresh_pace):
    from core import prompt_files
    caplog.set_level(logging.DEBUG, logger=prompt_files.logger.name)
    assert prompt_files.agent_face(str(tmp_path), '1802') is None
    said = _said(caplog, prompt_files.logger.name, logging.DEBUG)
    assert len(said) == 1, _messages(caplog)
    assert '1802' in said[0].getMessage()
    assert _said(caplog, prompt_files.logger.name, logging.WARNING) == []


def test_a_record_that_cannot_be_read_warns_once_with_its_traceback(tmp_path, caplog, fresh_pace):
    from core import prompt_files
    (tmp_path / '1803.json').write_text('{"teacher_avatar_id": 20', encoding='utf-8')
    with caplog.at_level(logging.WARNING, logger=prompt_files.logger.name):
        assert prompt_files.agent_face(str(tmp_path), '1803') is None
        assert prompt_files.agent_face(str(tmp_path), '1803') is None  # the next turn reads it again
    said = _said(caplog, prompt_files.logger.name, logging.WARNING)
    assert len(said) == 1, _messages(caplog)  # paced: once, not once per turn
    line = said[0].getMessage()
    assert '1803.json' in line, line
    # the one paced warning names what it costs a face read too, not only the privacy reads
    assert 'with no face of its own' in line, line
    assert said[0].exc_info is not None


def test_no_id_and_a_record_that_is_not_an_agent_name_no_face(tmp_path, caplog, fresh_pace):
    from core import prompt_files
    (tmp_path / '1804.json').write_text(json.dumps(['not', 'an', 'agent']), encoding='utf-8')
    (tmp_path / '1805.json').write_text(json.dumps({'name': 'No face'}), encoding='utf-8')
    with caplog.at_level(logging.WARNING, logger=prompt_files.logger.name):
        assert prompt_files.agent_face(str(tmp_path), None) is None
        assert prompt_files.agent_face(str(tmp_path), '') is None
        assert prompt_files.agent_face(str(tmp_path), '1804') is None
        assert prompt_files.agent_face(str(tmp_path), '1805') is None
    assert _said(caplog, prompt_files.logger.name, logging.WARNING) == []
