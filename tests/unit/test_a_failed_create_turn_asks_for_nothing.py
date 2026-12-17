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

Drives the REAL get_response_group with REAL autogen agents through the
harness of test_turn_runs_on_its_own_model; only the model call is captured.
"""
from unittest.mock import patch

import pytest

pytest.importorskip('autogen', reason='autogen not installed')

from hartos import create_recipe as cr  # noqa: E402
from hartos import helper as helper_fun  # noqa: E402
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
    # Every reader of a failed turn knows it: never stored or counted as an
    # answer, never a goal's result.
    assert is_user_facing_error(reply), reply
