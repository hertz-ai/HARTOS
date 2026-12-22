"""A delivered expert reply is saved in its own agent's history, once (#342 step 2).

WHAT IS WRONG (read 21 Dec 2026; D1 measured with hartos-d8)
  speculative_dispatcher._deliver_expert_response sends the expert's better
  answer to the person (chat topic, voice, messaging channel) but never saves
  it the way every other reply is saved (chat_messages.persist_and_publish_async,
  hart_intelligence_entry._chat_reply).  Its only saved copy is a side effect
  of the learning feed: WorldModelBridge.record_interaction writes a user +
  assistant pair with prompt_id str(None) == 'None', no msg_id and no agent.

  - Step 3 of #342 reads a person's turn from its own agent only; the
    default assistant reads rows saved with no prompt_id (IS NULL), so it
    never reads a 'None' row.  A delivered expert reply on the default
    assistant would vanish from its history (0 measured over 7 days on this
    desktop: latent).
  - A local_only person (no learning feed) gets no saved copy at all.
  - The draft write (:905) saves every draft a second time beside the
    canonical turn, including drafts never shown (95 over 7 days).

THE FIX (agreed with hartos-d8 as the step-2 prerequisite)
  1. _deliver_expert_response saves the delivered reply through the one
     canonical writer, under the turn's own agent and request id.
  2. The dispatcher's learning feed (_record_interaction_safely, used only by
     the draft :905 and the expert :2016) keeps feeding WorldModelBridge but
     passes persist_conversation=False, the flag four other callers already
     pass, so the bridge no longer writes chat rows of its own.

    python -m pytest tests/unit/test_a_delivered_expert_reply_is_saved_in_its_agents_history.py -q
"""
from __future__ import annotations

from unittest.mock import patch

import pytest


@pytest.fixture
def dispatcher():
    from integrations.agent_engine.model_registry import (
        ModelBackend, ModelRegistry, ModelTier)
    from integrations.agent_engine.speculative_dispatcher import (
        SpeculativeDispatcher)
    reg = ModelRegistry()
    reg.register(ModelBackend(
        model_id='draft', display_name='Draft', tier=ModelTier.DRAFT,
        config_list_entry={'model': 'd', 'api_key': 'x',
                           'base_url': 'http://localhost:1/v1',
                           'price': [0, 0]},
        avg_latency_ms=300.0, accuracy_score=0.45, is_local=True))
    d = SpeculativeDispatcher(model_registry=reg)
    d._health_probe_enabled = False
    return d


@pytest.fixture
def turn_rid():
    from hartos.threadlocal import thread_local_data
    before = thread_local_data.get_request_id()
    thread_local_data.set_request_id(request_id='rid-342')
    yield 'rid-342'
    thread_local_data.set_request_id(request_id=before)


class _Saves:
    def __init__(self):
        self.calls = []

    def __call__(self, user_id, role, content, **kw):
        self.calls.append((user_id, role, content, kw))


def _deliver(dispatcher, prompt_id, text='The expert answer.', fail_save=False):
    """Run the delivery with every outbound leg recorded, never sent."""
    published = []
    saves = _Saves()
    if fail_save:
        def saves_fn(*a, **k):
            raise RuntimeError('database locked')
    else:
        saves_fn = saves
    attr = (lambda name: (lambda topic, payload, **f: published.append(payload))
            if name == 'publish_async' else None)
    with patch('core.safe_hartos_attr.safe_hartos_attr', attr), \
         patch('integrations.social.chat_messages.persist_and_publish_async', saves_fn):
        dispatcher._deliver_expert_response('u342', prompt_id, 'spec-342', text)
    return saves.calls, published


def test_the_expert_reply_is_saved_under_its_agent_and_request(dispatcher, turn_rid):
    saves, published = _deliver(dispatcher, '361')
    assert published, 'the person still gets the reply'
    assert len(saves) == 1, 'a delivered expert reply has no saved copy of its own'
    user_id, role, content, kw = saves[0]
    assert (user_id, role, content) == ('u342', 'assistant', 'The expert answer.')
    assert kw.get('prompt_id') == '361'
    assert kw.get('request_id') == turn_rid


@pytest.mark.parametrize('no_agent', [None, '', 'None'])
def test_the_default_assistants_expert_reply_is_saved_with_no_prompt_id(
        dispatcher, turn_rid, no_agent):
    saves, _ = _deliver(dispatcher, no_agent)
    assert len(saves) == 1
    assert saves[0][3].get('prompt_id') is None, (
        "the default assistant reads rows with no prompt_id; 'None' hides the reply")


def test_a_failed_save_never_stops_the_reply_reaching_the_person(dispatcher, turn_rid):
    _, published = _deliver(dispatcher, '361', fail_save=True)
    assert published, 'a database error must not cost the person the reply'


def test_the_learning_feed_no_longer_writes_chat_rows(dispatcher):
    fed = []

    class _Bridge:
        def record_interaction(self, **kw):
            fed.append(kw)

    with patch('integrations.agent_engine.world_model_bridge.get_world_model_bridge',
               return_value=_Bridge()):
        dispatcher._record_interaction_safely(
            user_pref='auto', user_id='u342', prompt_id='361',
            prompt='hi', response='hello', model_id='draft')
    assert len(fed) == 1, 'learning still gets the interaction'
    assert fed[0].get('persist_conversation') is False, (
        'the turn is already saved by the canonical writer; the bridge copy '
        "is the 'None' duplicate")


def test_a_local_only_person_feeds_no_learning_and_still_keeps_the_reply(dispatcher, turn_rid):
    fed = []

    class _Bridge:
        def record_interaction(self, **kw):
            fed.append(kw)

    with patch('integrations.agent_engine.world_model_bridge.get_world_model_bridge',
               return_value=_Bridge()):
        dispatcher._record_interaction_safely(
            user_pref='local_only', user_id='u342', prompt_id='361',
            prompt='hi', response='hello', model_id='draft')
    assert fed == []
    saves, _ = _deliver(dispatcher, '361')
    assert len(saves) == 1, 'the saved reply is not part of the learning feed'
