"""A CREATE turn that ends with nothing in its group chat answers the one
failed-turn sentence, which asks the person for nothing.

Owner rulings 2026-11-26 ("Please send the same message again": "it shd be
automatically associated and understood in n context") and 2026-12-02 (never
answer a person "say it again"; the server has the words and replays them):
a failed turn states what happened and asks for nothing.

hartos/create_recipe.get_response_group answered an empty group chat with its
own sentence, "I encountered an issue processing your request. Please try
again." (two copies, after the termination hooks and after the loop).  It
asked the person to try again, and core.agent_tools.is_user_facing_error did
not know it, so every reader of a failed turn took it for an answer.  Stored
twice on the owner's desktop (conversation_entries, 2026-08-20; sweep 7,
18 Dec).  The turn now answers core.constants.LLM_GENERIC_ERROR_REPLY, the
one sentence for a failed turn with no more specific reason.

Two more exits of the same function made their own sentence for a raise
(#456).  Agents that could not be built answered "Error creating agents:
<the exception>": 3271 stored assistant rows on the owner's desktop,
2026-06-01 to 2026-10-25.  The exception there was the session key
('guest_...'), which the owner heard read aloud on 2026-08-29 (#716;
Nunba's chatbot_routes keeps a reply opening with those words from being
spoken).  A round that raised, after its recovery round, answered "I've
encountered an issue but I'm trying to auto heal and recover": 32 rows,
2026-08-20 to 2026-11-27.  Neither sentence is known to
is_user_facing_error, so a reader of the turn took it for an answer.  Both
now answer LLM_GENERIC_ERROR_REPLY, as the entry's own failed model call
does, and carry none of the exception's text: user_facing_error would have
put the short key back in the reply, behind an opening Nunba speaks.

Drives the REAL get_response_group with REAL autogen agents through the
harness of test_turn_runs_on_its_own_model; only the model call and, for the
build exit, the agent builder are the boundary.
"""
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip('autogen', reason='autogen not installed')

from hartos import create_recipe as cr  # noqa: E402
from hartos import helper as helper_fun  # noqa: E402
from hartos.helper import Action  # noqa: E402
from hartos.lifecycle_hooks import (  # noqa: E402
    ActionState, clear_action_states, get_action_state, set_action_state)
from hartos.threadlocal import thread_local_data  # noqa: E402
from tests.unit.test_turn_runs_on_its_own_model import (  # noqa: E402
    PROMPT, UP, USER, _create_session, _recorder, _stop)


@pytest.fixture
def emptied_turn(mock_flask_app):
    """A cached CREATE session whose step 1 waits for a fallback the turn does
    not drive (its fallback flag is off), and whose model round leaves the
    group chat empty, as autogen does after initiate_chat returns.  The turn
    runs on to the end of its loop: nobody asked it to pause.  The session
    has no ledger (the boundary: a miss would load one from Redis)."""
    thread_local_data.clear_model_config_override()
    s = _create_session(mock_flask_app)
    s.starter.initiate_chat.side_effect = _recorder(s.seen['turn'], s.g)  # says nothing
    extra = [patch.object(helper_fun, 'pause_requested', return_value=False),
             patch.object(cr, 'user_ledgers', {})]
    for p in extra:
        p.start()
    for state in (ActionState.IN_PROGRESS, ActionState.STATUS_VERIFICATION_REQUESTED,
                  ActionState.COMPLETED, ActionState.FALLBACK_REQUESTED):
        set_action_state(UP, 1, state)
    assert get_action_state(UP, 1) == ActionState.FALLBACK_REQUESTED
    try:
        yield s
    finally:
        _stop(extra)
        _stop(s.patches)
        clear_action_states(UP)
        thread_local_data.clear_model_config_override()


def test_a_create_turn_whose_chat_ends_empty_asks_the_person_for_nothing(emptied_turn):
    """FAILS BEFORE THE FIX: the reply was "I encountered an issue processing
    your request. Please try again."."""
    from core.agent_tools import is_user_facing_error
    from core.constants import LLM_GENERIC_ERROR_REPLY
    reply = cr.get_response_group(USER, 'take the step', PROMPT)
    assert emptied_turn.seen['turn'], 'the turn never reached its model round'
    assert emptied_turn.g.gc.messages == [], 'the round left something in the chat'
    assert reply == LLM_GENERIC_ERROR_REPLY, reply
    assert 'again' not in reply.lower(), reply
    # Every reader of a failed turn knows it: stored, but never read back as
    # an answer and never a goal's result.
    assert is_user_facing_error(reply), reply


@pytest.fixture
def unbuildable_session(mock_flask_app):
    """A CREATE session with no agents yet, whose agent build raises."""
    thread_local_data.clear_model_config_override()
    clear_action_states(UP)
    err = KeyError('guest_123_456')
    build = MagicMock(side_effect=err)
    patches = [patch.object(cr, 'user_tasks', {UP: Action(['Do the step'])}),
               patch.object(cr, 'user_agents', {}),
               patch.object(cr, 'messages', {}),
               patch.object(cr, 'create_agents', build)]
    for p in patches:
        p.start()
    try:
        yield err, build
    finally:
        _stop(patches)
        clear_action_states(UP)
        thread_local_data.clear_model_config_override()


def test_a_create_turn_whose_agents_cannot_be_built_speaks_no_internals(
        unbuildable_session):
    """FAILS BEFORE THE FIX: the reply was "Error creating agents:
    'guest_123_456'", the session key read aloud (#716)."""
    from core.agent_tools import is_user_facing_error
    from core.constants import LLM_GENERIC_ERROR_REPLY
    err, build = unbuildable_session
    reply = cr.get_response_group(USER, 'take the step', PROMPT)
    assert build.call_count == 1, 'the turn never tried to build its agents'
    assert reply == LLM_GENERIC_ERROR_REPLY, reply
    assert 'guest_123_456' not in reply, reply
    assert is_user_facing_error(reply), reply


@pytest.fixture
def raising_round(mock_flask_app):
    """A cached CREATE session whose round raises, as autogen does when the
    model calls two tools at once; the Helper's recovery round runs."""
    thread_local_data.clear_model_config_override()
    s = _create_session(mock_flask_app)
    err = RuntimeError('two tool calls in one message')
    s.starter.initiate_chat.side_effect = err
    recovery = patch.object(s.g.h, 'initiate_chat')
    s.recovery = recovery.start()
    try:
        yield s, err
    finally:
        recovery.stop()
        _stop(s.patches)
        clear_action_states(UP)
        thread_local_data.clear_model_config_override()


def test_a_create_turn_whose_round_raises_answers_a_failed_turn(raising_round):
    """FAILS BEFORE THE FIX: the reply was "I've encountered an issue but I'm
    trying to auto heal and recover", which no reader knew as a failed turn."""
    from core.agent_tools import is_user_facing_error
    from core.constants import LLM_GENERIC_ERROR_REPLY
    s, err = raising_round
    reply = cr.get_response_group(USER, 'take the step', PROMPT)
    assert s.starter.initiate_chat.call_count == 1, 'the round never ran'
    # The recovery round still runs: only the reply changes.
    assert s.recovery.call_count == 1, s.recovery.call_args_list
    assert reply == LLM_GENERIC_ERROR_REPLY, reply
    assert str(err) not in reply, reply
    assert is_user_facing_error(reply), reply
