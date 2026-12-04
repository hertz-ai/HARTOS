"""Text written in answer to REUSE's synthesis steer is the turn's reply, so it
is never shown to the person as "thinking" first (#20-C C1b).

Measured on request bf716210 (agent 355, 2026-12-01, Nunba server.log): the
ChatInstructor posted the INCOMPLETE synthesis steer ("... Write the ANSWER
for the user now ..."), the Assistant ran get_data_by_key ("Varnila"), the
StatusVerifier wrote a message2userfinal JSON, and the Assistant then wrote
the reply as plain prose:

    12:27:12  thinking bubble: "Hello! The word you requested is 'apple'. ..."
    12:27:53  [SYNTHESIS] ... delivering the last real one instead
              (from=Assistant, head="Hello! The word you requested ...")

so the person saw the same words twice, first as thinking.  e10ffe247 stopped
the verifier's JSON and the steer from showing; this is the Assistant's half.

The rule is keyed on what the steer says (_REUSE_SYNTHESIS_ANSWER_VALUE, the
clause both synthesis steers end with), never on the reply's wording, and it
lives in REUSE's thinking wrapper (CREATE has no synthesis steer).  It walks
back to the newest STEERING-seat message, past the verifier: a verdict does
not change what the Assistant was asked to write (in bf716210 the verifier
spoke between the steer and the reply, message 9 of 10).
"""
from __future__ import annotations

import ast
import inspect

import pytest

RR = 'hartos.reuse_recipe'

_APPLE_REPLY = ("Hello! The word you requested is 'apple'. We also found that "
                "your child's name is Varnila. How is Varnila doing today?")


@pytest.fixture
def rr():
    return pytest.importorskip(RR)


def _turn(rr, *, steer=True, incomplete=True, verifier_after=True):
    """The bf716210 group log, message for message."""
    msgs = [
        {'role': 'user', 'name': 'User',
         'content': "Perform this action -> Action #1:get_data_by_key: "
                    "child_name\n\nHello can we practice the word apple"},
        {'role': 'user', 'name': 'StatusVerifier',
         'content': '{"status": "pending", "action_id": 1}'},
    ]
    if steer:
        text = (rr._REUSE_SYNTHESIS_STEER_INCOMPLETE.format(
                    unrun='these tools did not run for action 1: '
                          'get_data_by_key; actions 2 to 12 were not reached')
                if incomplete else rr._REUSE_SYNTHESIS_STEER)
        msgs.append({'role': 'user', 'name': 'ChatInstructor', 'content': text})
    msgs.append({'role': 'tool', 'name': 'Assistant', 'content': 'Varnila'})
    if verifier_after:
        msgs.append({'role': 'user', 'name': 'StatusVerifier',
                     'content': '{"message2userfinal": "%s"}' % _APPLE_REPLY})
    msgs.append({'role': 'user', 'name': 'Assistant', 'content': _APPLE_REPLY})
    return msgs


def test_the_answer_to_the_steer_is_not_a_thought(rr):
    """bf716210 as it ran: steer, tool, verifier, then the Assistant's prose."""
    assert rr._reuse_answers_the_synthesis_steer(_turn(rr)) is True


def test_the_same_prose_with_no_steer_is_still_a_thought(rr):
    assert rr._reuse_answers_the_synthesis_steer(
        _turn(rr, steer=False)) is False


def test_the_verifier_between_steer_and_reply_does_not_end_the_answer(rr):
    """The verifier is a control seat but not the steering one: its verdict
    does not change what the Assistant was asked to write."""
    assert rr._reuse_answers_the_synthesis_steer(
        _turn(rr, verifier_after=True)) is True
    assert rr._reuse_answers_the_synthesis_steer(
        _turn(rr, verifier_after=False)) is True


def test_the_complete_steer_counts_too(rr):
    assert rr._reuse_answers_the_synthesis_steer(
        _turn(rr, incomplete=False)) is True


def test_a_newer_dispatch_ends_the_answer(rr):
    """A later steering-seat message that is not the synthesis steer (the
    next action's dispatch) means the text after it is work again."""
    msgs = _turn(rr)
    msgs.insert(-1, {'role': 'user', 'name': 'ChatInstructor',
                     'content': 'Perform this action -> Action #2:say the word'})
    assert rr._reuse_answers_the_synthesis_steer(msgs) is False


def test_the_reuse_thinking_wrapper_asks_it(rr):
    """The wrapper REUSE's selectors call is where the rule applies."""
    tree = ast.parse(inspect.getsource(rr))
    wrappers = [n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef)
                and n.name == 'publish_intermediate_thoughts_to_user']
    assert wrappers, 'publish_intermediate_thoughts_to_user is gone'
    for fn in wrappers:
        called = {c.func.id for c in ast.walk(fn)
                  if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
        assert '_reuse_answers_the_synthesis_steer' in called, fn.lineno
