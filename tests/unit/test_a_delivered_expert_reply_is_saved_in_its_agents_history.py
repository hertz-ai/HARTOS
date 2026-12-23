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
  1. A delivered HIVE expert reply is saved through the one canonical
     writer, under the turn's own agent and request id, as words (no media
     tags).  A LOCAL expert ran through the full inner /chat, whose
     _chat_reply already saved it: saving it again made two rows and two
     chat.new events (review rv_342c F1, F2).
  2. The dispatcher's learning feed (_record_interaction_safely, used only by
     the draft :905 and the expert :2016) keeps feeding WorldModelBridge but
     passes persist_conversation=False, the flag four other callers already
     pass, so the bridge no longer writes chat rows of its own.

    python -m pytest tests/unit/test_a_delivered_expert_reply_is_saved_in_its_agents_history.py -q
"""
from __future__ import annotations

from unittest.mock import patch

import pytest


def _backend(model_id, is_local):
    from integrations.agent_engine.model_registry import ModelBackend, ModelTier
    return ModelBackend(
        model_id=model_id, display_name=model_id, tier=ModelTier.EXPERT,
        config_list_entry={'model': model_id, 'api_key': 'x',
                           'base_url': 'http://localhost:1/v1',
                           'price': [0, 0]},
        avg_latency_ms=300.0, accuracy_score=0.9, is_local=is_local)


@pytest.fixture
def dispatcher(monkeypatch):
    from integrations.agent_engine.model_registry import ModelRegistry
    from integrations.agent_engine.speculative_dispatcher import (
        SpeculativeDispatcher)
    import security.hive_guardrails as hg
    monkeypatch.setattr(hg.ConstitutionalFilter, 'check_prompt',
                        staticmethod(lambda p: (True, '')))
    d = SpeculativeDispatcher(model_registry=ModelRegistry())
    d._health_probe_enabled = False
    return d


@pytest.fixture
def turn_rid():
    from hartos.threadlocal import thread_local_data
    before = thread_local_data.get_request_id()
    thread_local_data.set_request_id(request_id='rid-342')
    yield 'rid-342'
    thread_local_data.set_request_id(request_id=before)


def _expert_turn(dispatcher, prompt_id, is_local=False,
                 text='The expert answer.', fail_save=False):
    """One collapsed expert turn: the real path from the expert's reply to
    its delivery, every outbound leg recorded, never sent.  A local expert's
    inner /chat saves its own reply (_chat_reply), so the stand-in does."""
    published, saves = [], []

    def save(user_id, role, content, **kw):
        if fail_save:
            raise RuntimeError('database locked')
        saves.append((user_id, role, content, kw))

    def expert(*_a, **_k):
        if is_local:
            save('u342', 'assistant', text, prompt_id=prompt_id or None,
                 request_id='rid-342')
        return text

    attr = (lambda name: (lambda topic, payload, **f: published.append(payload))
            if name == 'publish_async' else None)
    model = _backend('local-4b' if is_local else 'hive-27b', is_local)
    dispatcher._registry.register(model)
    with patch('core.safe_hartos_attr.safe_hartos_attr', attr), \
         patch('integrations.social.chat_messages.persist_and_publish_async', save), \
         patch.object(dispatcher, '_dispatch_expert_langchain', expert), \
         patch.object(dispatcher, '_record_interaction_safely'):
        dispatcher._run_collapsed_expert_path(
            'spec-342', 'a question', 'One moment...', model,
            user_id='u342', prompt_id=prompt_id, goal_id=None, goal_type=None)
    return saves, published


def test_a_hive_experts_reply_is_saved_under_its_agent_and_request(dispatcher, turn_rid):
    saves, published = _expert_turn(dispatcher, '361')
    assert published, 'the person still gets the reply'
    assert len(saves) == 1, 'a delivered hive reply has no saved copy of its own'
    user_id, role, content, kw = saves[0]
    assert (user_id, role, content) == ('u342', 'assistant', 'The expert answer.')
    assert kw.get('prompt_id') == '361'
    assert kw.get('request_id') == turn_rid


def test_a_local_experts_reply_is_saved_once_by_its_own_chat_turn(dispatcher, turn_rid):
    """rv_342c F1: the inner /chat saved it; a second save showed it twice."""
    saves, published = _expert_turn(dispatcher, '361', is_local=True)
    assert published, 'the person still gets the reply'
    assert len(saves) == 1, f'saved {len(saves)} times'


def test_the_saved_reply_is_words_without_media_tags(dispatcher, turn_rid):
    """rv_342c F2: a remembered tag comes back in a later prompt."""
    saves, published = _expert_turn(
        dispatcher, '361', text='Here it is. <sing>la la la</sing>')
    assert len(saves) == 1
    assert '<sing>' not in saves[0][2], saves[0][2]
    assert saves[0][2] == published[0], 'the history holds what the person was shown'


@pytest.mark.parametrize('no_agent', [None, '', 'None'])
def test_the_default_assistants_hive_reply_is_saved_with_no_prompt_id(
        dispatcher, turn_rid, no_agent):
    saves, _ = _expert_turn(dispatcher, no_agent)
    assert len(saves) == 1
    assert saves[0][3].get('prompt_id') is None, (
        "the default assistant reads rows with no prompt_id; 'None' hides the reply")


def test_a_failed_save_never_stops_the_reply_reaching_the_person(dispatcher, turn_rid):
    _, published = _expert_turn(dispatcher, '361', fail_save=True)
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
    saves, _ = _expert_turn(dispatcher, '361')
    assert len(saves) == 1, 'the saved reply is not part of the learning feed'
