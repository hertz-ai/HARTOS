"""An idle read that fails says why.

Four readers in integrations.agent_engine.dispatch tell background work
whether the machine is free:
- machine_is_idle: the one idle detector's answer.
- gate_closed_for_the_person: the starvation override's check.
- seconds_since_user_chat: the idle face clip's quiet-period read.
- is_user_recently_active: the yield gate's chat read, which in a process
  that never served a chat reads the same cross-process marker.

When the read under them failed, each returned its fallback with no log
line.  8e9ffcbcd named the first two out of scope; the review of eab78f934
named the fourth.  That breaks the owner's rule (2026-07-15) that no
exception is gulped silently.  Each fallback stays.  The failure now
leaves one warning with its traceback, and a readable state still logs
nothing.

    python -m pytest tests/unit/test_an_idle_read_that_fails_says_why.py -q
"""
from __future__ import annotations

import os
import sys
from unittest.mock import Mock

_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import pytest  # noqa: E402


def _unreadable(*_a, **_k):
    raise RuntimeError('the state could not be read')


class _Governor:
    def __init__(self, mode):
        self._mode = mode

    def get_mode(self):
        return self._mode


class _Dispatch:
    """The real dispatch module, plus the Mock standing in for its logger's
    warning (kept here, not set on the module)."""

    def __init__(self, module, warning):
        self._module = module
        self.warning = warning

    def __getattr__(self, name):
        return getattr(self._module, name)


@pytest.fixture
def dispatch(monkeypatch):
    from integrations.agent_engine import dispatch as module
    warning = Mock()
    monkeypatch.setattr(module.logger, 'warning', warning)
    return _Dispatch(module, warning)


def _one_warning_with_traceback(warning, words):
    said = [c for c in warning.call_args_list
            if words in str(c.args[0] if c.args else '').lower()]
    assert len(said) == 1, warning.call_args_list
    assert said[0].kwargs.get('exc_info') is True, said[0]


# 1. machine_is_idle ---------------------------------------------------------

def test_a_governor_that_cannot_be_read_is_not_idle_and_says_why(dispatch, monkeypatch):
    from core import resource_governor
    monkeypatch.setattr(resource_governor, 'get_governor', _unreadable)

    assert dispatch.machine_is_idle() is False
    _one_warning_with_traceback(dispatch.warning, 'idle')


@pytest.mark.parametrize('mode, idle', [('idle', True), ('active', False), ('sleep', False)])
def test_a_readable_governor_logs_nothing(dispatch, monkeypatch, mode, idle):
    from core import resource_governor
    monkeypatch.setattr(resource_governor, 'get_governor', lambda: _Governor(mode))

    assert dispatch.machine_is_idle() is idle
    assert not dispatch.warning.called, dispatch.warning.call_args_list


# 2. gate_closed_for_the_person -----------------------------------------------

def test_a_foreground_read_that_fails_closes_the_gate_and_says_why(dispatch, monkeypatch):
    from core import foreground
    monkeypatch.setattr(foreground, 'foreground_active', _unreadable)

    assert dispatch.gate_closed_for_the_person() is True
    _one_warning_with_traceback(dispatch.warning, 'request')


@pytest.mark.parametrize('in_flight, mode, closed', [
    (True, 'idle', True), (False, 'idle', False), (False, 'active', True)])
def test_a_readable_gate_logs_nothing(dispatch, monkeypatch, in_flight, mode, closed):
    from core import foreground, resource_governor
    monkeypatch.setattr(foreground, 'foreground_active', lambda: in_flight)
    monkeypatch.setattr(dispatch._module, 'get_last_yield_reason', lambda: None)
    monkeypatch.setattr(resource_governor, 'get_governor', lambda: _Governor(mode))

    assert dispatch.gate_closed_for_the_person() is closed
    assert not dispatch.warning.called, dispatch.warning.call_args_list


# 3. seconds_since_user_chat ---------------------------------------------------

def test_a_chat_marker_that_cannot_be_read_says_why(dispatch, monkeypatch):
    from core import foreground
    # No in-process stamp, so the cross-process marker is read.
    monkeypatch.setattr(dispatch._module, '_last_user_chat_at', 0.0)
    monkeypatch.setattr(foreground, 'marker_age_s', _unreadable)

    assert dispatch.seconds_since_user_chat() is None
    _one_warning_with_traceback(dispatch.warning, 'chatted')


@pytest.mark.parametrize('age', [None, 42.0])
def test_a_readable_chat_marker_logs_nothing(dispatch, monkeypatch, age):
    from core import foreground
    monkeypatch.setattr(dispatch._module, '_last_user_chat_at', 0.0)
    monkeypatch.setattr(foreground, 'marker_age_s', lambda *a, **k: age)

    assert dispatch.seconds_since_user_chat() == age
    assert not dispatch.warning.called, dispatch.warning.call_args_list


# 4. is_user_recently_active ---------------------------------------------------

def _no_chat_or_create_in_this_process(dispatch, monkeypatch):
    # The agent daemon's own process: it never served a chat and runs no
    # CREATE, so only the cross-process marker can answer.
    monkeypatch.setattr(dispatch._module, '_last_user_chat_at', 0.0)
    monkeypatch.setattr(dispatch._module, '_active_create_sessions', 0)


def test_a_chat_marker_that_cannot_be_read_is_no_recent_chat_and_says_why(dispatch, monkeypatch):
    from core import foreground
    _no_chat_or_create_in_this_process(dispatch, monkeypatch)
    monkeypatch.setattr(foreground, 'marker_age_s', _unreadable)

    assert dispatch.is_user_recently_active() is False
    _one_warning_with_traceback(dispatch.warning, 'chatted')


@pytest.mark.parametrize('age, active', [(None, False), (42.0, True)])
def test_a_readable_chat_marker_answers_the_gate_and_logs_nothing(
        dispatch, monkeypatch, age, active):
    from core import foreground
    _no_chat_or_create_in_this_process(dispatch, monkeypatch)
    monkeypatch.setattr(foreground, 'marker_age_s', lambda *a, **k: age)

    assert dispatch.is_user_recently_active() is active
    assert not dispatch.warning.called, dispatch.warning.call_args_list
