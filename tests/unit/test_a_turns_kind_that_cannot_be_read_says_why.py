"""A turn whose kind cannot be read says why.

Whose turn is in flight -- a person's, who can answer a question, or a
background (daemon) run's, with nobody to answer -- is read by one helper,
integrations.agent_engine.dispatch.is_current_request_autonomous.  Its answer
picks CREATE's AUTONOMOUS or INTERACTIVE assistant prompt, decides whether a
step that asked waits for its answer, and decides whether the
computer-control ask waits for the owner.

When that read failed, the helper and three of its callers (CREATE's
assistant build, create_recipe._a_persons_turn and
vlm.safety.computer_control_block) fell back to "a person's turn" with no
log line (review of 629a969db, rv_629a), against the owner's rule
(2026-07-15) that no exception is gulped silently.  The fallback stays; the
failure now leaves a warning with its traceback, and a readable turn still
logs nothing.

    python -m pytest tests/unit/test_a_turns_kind_that_cannot_be_read_says_why.py -q
"""
from __future__ import annotations

import os
import sys
from unittest.mock import Mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import pytest  # noqa: E402

from tests.unit.test_create_loop_end_to_end import create_env  # noqa: E402,F401

SAID = 'could not tell whose turn'


def _unreadable(*_a, **_k):
    raise RuntimeError('the request kind could not be read')


def _said(mock, words=SAID):
    return [c for c in mock.call_args_list
            if words in str(c.args[0] if c.args else '').lower()]


def _one_warning_with_traceback(warning):
    said = _said(warning)
    assert len(said) == 1, warning.call_args_list
    assert said[0].kwargs.get('exc_info') is True, said[0]


# 1. The helper ----------------------------------------------------------------

def test_a_request_id_that_cannot_be_read_is_a_persons_turn_and_says_why(monkeypatch):
    from hartos.threadlocal import thread_local_data
    from integrations.agent_engine import dispatch
    monkeypatch.setattr(thread_local_data, 'get_request_id', _unreadable)
    warning = Mock()
    monkeypatch.setattr(dispatch.logger, 'warning', warning)

    assert dispatch.is_current_request_autonomous() is False
    _one_warning_with_traceback(warning)


@pytest.mark.parametrize('rid, autonomous', [
    ('daemon_goal-1', True), ('user-request-1', False), ('', False), (None, False)])
def test_a_readable_request_id_logs_nothing(monkeypatch, rid, autonomous):
    from hartos.threadlocal import thread_local_data
    from integrations.agent_engine import dispatch
    monkeypatch.setattr(thread_local_data, 'get_request_id', lambda: rid)
    warning = Mock()
    monkeypatch.setattr(dispatch.logger, 'warning', warning)

    assert dispatch.is_current_request_autonomous() is autonomous
    assert not warning.called, warning.call_args_list


# 2. CREATE ----------------------------------------------------------------------

def test_a_step_gate_that_cannot_tell_whose_turn_it_is_says_why(create_env, monkeypatch):
    from integrations.agent_engine import dispatch
    cr = create_env.cr
    monkeypatch.setattr(dispatch, 'is_current_request_autonomous', _unreadable)
    # 'agent_logger' does not propagate once the CREATE module is imported.
    warning = Mock()
    monkeypatch.setattr(cr.tool_logger, 'warning', warning)

    assert cr._a_persons_turn() is True
    _one_warning_with_traceback(warning)


def test_a_create_turn_that_cannot_tell_whose_turn_it_is_gets_the_persons_prompt_and_says_why(
        create_env, monkeypatch):
    from hartos.helper import Action
    from integrations.agent_engine import dispatch
    from tests.unit.test_create_loop_end_to_end import ACTIONS, PROMPT_ID, UP, USER_ID
    cr = create_env.cr
    # The flow's actions, as recipe() hands them to create_agents.
    cr.user_tasks[UP] = Action(list(ACTIONS))
    monkeypatch.setattr(dispatch, 'is_current_request_autonomous', _unreadable)
    built = {}
    real_build = cr.instantiate_assistant_agent

    def build(*a, **k):
        built.update(k)
        return real_build(*a, **k)

    monkeypatch.setattr(cr, 'instantiate_assistant_agent', build)
    warning = Mock()
    monkeypatch.setattr(cr.tool_logger, 'warning', warning)

    with create_env.app.app_context():
        out = cr.create_agents(USER_ID, 'Summarise three sources on local AI costs',
                               PROMPT_ID)

    assert out[6]['assistant'] is not None
    assert built['autonomous'] is False
    _one_warning_with_traceback(warning)


# 3. Computer control --------------------------------------------------------------

def test_a_computer_control_ask_that_cannot_tell_whose_turn_it_is_waits_and_says_why(
        monkeypatch):
    from integrations.agent_engine import capability_setup, dispatch
    from integrations.vlm import safety
    monkeypatch.setattr(capability_setup, 'setup_owner', lambda: 'owner-1')
    monkeypatch.setattr(dispatch, 'is_current_request_autonomous', _unreadable)
    monkeypatch.setattr(safety, '_computer_control_reason', lambda agent: 'asks')
    answers = iter([None, True])
    monkeypatch.setattr(safety, '_computer_control_answer',
                        lambda owner, agent, reason: next(answers))
    warning = Mock()
    monkeypatch.setattr(safety.logger, 'warning', warning)
    slept = []

    assert safety.computer_control_block('88659566083', sleep=slept.append) is None
    # A watched turn waits for the owner's answer; a daemon run would not.
    assert len(slept) == 1, slept
    _one_warning_with_traceback(warning)
