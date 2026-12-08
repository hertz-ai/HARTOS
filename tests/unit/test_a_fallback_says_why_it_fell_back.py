"""A fallback says why it fell back.

Owner rule (07-15): "all errors shd be propagated and thrown and seen in logs"
and "no exceptions shd be gulped silently".  A catch may stay so the work goes
on, but it says why:
- an unexpected failure logs a warning that carries the traceback;
- an expected fallback logs a debug line.

hartos-c9's audit of its own lane (12-06) found these catches still silent:

- core.llm_outbound_logger._not_a_completion: the wire reading a 2xx reply
  for its completion.  Every expected miss returns before the catch, so a
  failure there is unexpected: warning.
- core.token_utils._encoded_tokens and truncate_text_to_tokens: the token
  count and the token cut when the encoder refuses a text.  tiktoken refuses
  a text that holds a special-token string, so this is expected: debug,
  naming the length and the error, never the text.
- core.token_utils._get_encoding: tiktoken failing to load, which turns every
  count in the process into the approximation: warning, once.  And a model
  name tiktoken does not map (any model but OpenAI's), counted as cl100k_base:
  expected, so debug, once per name.
- hartos.reuse_recipe._reuse_park_for_its_person: a background step's
  hand-off to its person when the step's words cannot be read: warning.
- speculative_dispatcher._expert_background_task: the speculative expert's
  worker when the turn's request id cannot be bound: warning, because its
  calls may then run under the previous task's id.

The turn's prompt parts have their own file
(test_a_turns_prompt_parts_never_fail_silently.py).

Real: each function.  Faked: the part that fails, plus the boundaries the
hand-off and the expert reach: the goal's database row, the ledger
registry, and the expert's own run.

    python -m pytest tests/unit/test_a_fallback_says_why_it_fell_back.py -q
"""
from __future__ import annotations

import logging
import os
import sys
import threading
from unittest.mock import Mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _said(caplog, logger_name, level):
    return [r for r in caplog.records
            if r.name == logger_name and r.levelno == level]


def _messages(caplog):
    return [r.getMessage() for r in caplog.records][-10:]


# 1. The wire ----------------------------------------------------------------

class _BodyThatCannotBeRead:
    """A reply whose buffered body raises when it is read."""

    @property
    def _content(self):
        raise RuntimeError('body unreadable')


def test_a_reply_whose_body_cannot_be_read_passes_on_as_it_came_and_says_why(caplog):
    from core import llm_outbound_logger as lol
    with caplog.at_level(logging.WARNING, logger=lol.logger.name):
        assert lol._not_a_completion(_BodyThatCannotBeRead(), 200) is None
    said = _said(caplog, lol.logger.name, logging.WARNING)
    assert len(said) == 1, _messages(caplog)
    assert 'could not be read for its completion' in said[0].getMessage()
    assert said[0].exc_info


# 2. The token count ---------------------------------------------------------

class _Refuses:
    """An encoder that refuses the text, as tiktoken refuses a text holding
    a special-token string."""
    name = 'refuses'

    def encode(self, text):
        raise ValueError('disallowed special token')

    def decode(self, ids):
        raise AssertionError('never reached: encode refused')


def test_a_text_the_encoder_refuses_is_counted_by_the_approximation_and_says_so(
        monkeypatch, caplog):
    from core import token_utils
    monkeypatch.setattr(token_utils, '_get_encoding', lambda model=None: _Refuses())
    caplog.set_level(logging.DEBUG, logger=token_utils.__name__)
    assert token_utils.count_tokens_for_text('x' * 35) == 10
    said = _said(caplog, token_utils.__name__, logging.DEBUG)
    assert len(said) == 1, _messages(caplog)
    line = said[0].getMessage()
    assert '35' in line and 'ValueError' in line, line
    assert 'xxx' not in line, 'the text itself is never logged'


def test_a_text_the_encoder_refuses_is_cut_by_the_approximation_and_says_so(
        monkeypatch, caplog):
    from core import token_utils
    monkeypatch.setattr(token_utils, '_get_encoding', lambda model=None: _Refuses())
    caplog.set_level(logging.DEBUG, logger=token_utils.__name__)
    assert token_utils.truncate_text_to_tokens('x' * 35, 4) == 'x' * 14
    said = _said(caplog, token_utils.__name__, logging.DEBUG)
    assert len(said) == 1, _messages(caplog)
    line = said[0].getMessage()
    assert '35' in line and 'ValueError' in line, line
    assert 'xxx' not in line, 'the text itself is never logged'


def test_tiktoken_that_cannot_load_is_said_once_and_every_count_is_the_approximation(
        monkeypatch, caplog):
    from core import token_utils
    monkeypatch.setattr(token_utils, '_TIKTOKEN_OK', None)
    monkeypatch.setattr(token_utils, '_ENC_CACHE', {})
    monkeypatch.setitem(sys.modules, 'tiktoken', None)
    with caplog.at_level(logging.WARNING, logger=token_utils.__name__):
        assert token_utils.count_tokens_for_text('x' * 35) == 10
        assert token_utils.count_tokens_for_text('y' * 70) == 20
    said = _said(caplog, token_utils.__name__, logging.WARNING)
    assert len(said) == 1, _messages(caplog)
    assert 'tiktoken could not load' in said[0].getMessage()
    assert said[0].exc_info


class _Cl100k:
    """cl100k_base, one token per five characters."""
    name = 'cl100k_base'

    def encode(self, text):
        return list(range(len(text) // 5))


class _TiktokenThatMapsNoModel:
    """tiktoken as it answers a model name it does not map: KeyError from
    encoding_for_model, cl100k_base from get_encoding."""

    def encoding_for_model(self, model):
        raise KeyError(f'Could not automatically map {model} to a tokeniser.')

    def get_encoding(self, name):
        assert name == 'cl100k_base', name
        return _Cl100k()


def test_a_model_tiktoken_does_not_map_is_counted_as_cl100k_base_and_says_so_once(
        monkeypatch, caplog):
    from core import token_utils
    monkeypatch.setattr(token_utils, '_TIKTOKEN_OK', None)
    monkeypatch.setattr(token_utils, '_ENC_CACHE', {})
    monkeypatch.setitem(sys.modules, 'tiktoken', _TiktokenThatMapsNoModel())
    caplog.set_level(logging.DEBUG, logger=token_utils.__name__)
    assert token_utils.count_tokens_for_text('x' * 35, model='qwen3.5-4b') == 7
    assert token_utils.count_tokens_for_text('y' * 70, model='qwen3.5-4b') == 14
    said = _said(caplog, token_utils.__name__, logging.DEBUG)
    assert len(said) == 1, _messages(caplog)
    line = said[0].getMessage()
    assert 'qwen3.5-4b' in line and 'KeyError' in line and 'cl100k_base' in line, line
    assert _said(caplog, token_utils.__name__, logging.WARNING) == []


# 3. A background step's hand-off to its person ------------------------------

def test_a_hand_off_whose_step_words_cannot_be_read_goes_without_them_and_says_why(
        monkeypatch, caplog):
    import flask
    import hartos.reuse_recipe as rr
    from core.chat_client import daemon_request_id
    session = 'fallback_u9_9'
    # user_tasks is a TTLCache with no loader, so this session's read raises.
    assert rr.user_tasks.get(session) is None
    handed = Mock(return_value='human')
    monkeypatch.setattr(rr, 'hand_goal_to_its_person', handed)
    monkeypatch.setattr(rr, '_reuse_action_flow', lambda *a, **k: 0)
    with flask.Flask('fallback_says_why').app_context(), \
            caplog.at_level(logging.WARNING):
        stage = rr._reuse_park_for_its_person(
            session, 3, 'Which picture?', daemon_request_id('goal-9'), 'held', '9')
    assert stage == 'human'
    assert handed.call_count == 1
    assert handed.call_args.args[4] == '', handed.call_args
    said = [r for r in caplog.records
            if 'could not be read for the hand-off' in r.getMessage()]
    assert len(said) == 1, _messages(caplog)
    assert said[0].levelno == logging.WARNING and said[0].exc_info
    assert 'action 3' in said[0].getMessage() and session in said[0].getMessage()


# 4. The speculative expert's worker ------------------------------------------

class _Unbindable:
    """A thread-local store that cannot take the turn's request id."""

    def set_request_id(self, request_id=None):
        raise RuntimeError('worker unbindable')


def test_an_expert_whose_turn_id_cannot_be_bound_still_runs_and_says_why(
        monkeypatch, caplog):
    import hartos.threadlocal as threadlocal
    from integrations.agent_engine import speculative_dispatcher as sd
    from security.hive_guardrails import HiveCircuitBreaker
    # A fresh process has no halt; the breaker itself is not touched.
    assert HiveCircuitBreaker.is_halted() is False
    monkeypatch.setattr(threadlocal, 'thread_local_data', _Unbindable())
    d = sd.SpeculativeDispatcher.__new__(sd.SpeculativeDispatcher)
    d._lock = threading.Lock()
    d._active = {'spec-7': object()}
    ran = []
    monkeypatch.setattr(d, '_run_collapsed_expert_path',
                        lambda *a, **k: ran.append(a[0]))
    with caplog.at_level(logging.WARNING, logger=sd.logger.name):
        # goal_id None: the reservation release returns before any budget.
        d._expert_background_task('spec-7', 'p', 'f', None, 'u', 'p1', None, 't',
                                  request_id='rid-7')
    assert ran == ['spec-7']
    assert 'spec-7' not in d._active
    said = [r for r in caplog.records
            if 'spec-7' in r.getMessage() and 'request id' in r.getMessage()]
    assert len(said) == 1, _messages(caplog)
    assert said[0].levelno == logging.WARNING and said[0].exc_info
