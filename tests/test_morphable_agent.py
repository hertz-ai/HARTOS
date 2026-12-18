"""
Unit tests for the morphable Nunba agent (R2).

Tests cover:
  - task_ledger.TaskLedger as a pure-data record (no decisions).
  - task_ledger.get_or_create singleton behaviour.
  - morphable_agent._match_specialist delegation to agentic_router.
  - morphable_agent._rotation_for_state pure-logic rotation table.
  - morphable_agent.dispatch_morphable_turn end-to-end (heuristic
    fallback path).
  - morphable_agent.is_nunba_conversation handle matching.

Deterministic + offline-friendly.  The live reply is a turn of this node's
own assistant on its /chat (agentic_router.agent_turn_reply with no
prompt_id, the one sender a call turn and ask_agent use); it is fail-safe
(None on any failure -> heuristic).  Only the boundary is mocked: the HTTP
post, the backend URL and the token mint.  An autouse fixture makes /chat
unreachable, so the heuristic-path tests run with no real loopback POST, and
TestDispatchLiveReply covers the real-reply wire + its fallbacks.
"""

from __future__ import annotations

import pytest
from unittest.mock import Mock, patch

from integrations.social import task_ledger, morphable_agent


@pytest.fixture(autouse=True)
def reset_ledger_store():
    task_ledger._LEDGERS.clear()
    yield
    task_ledger._LEDGERS.clear()


@pytest.fixture(autouse=True)
def chat(monkeypatch):
    """This node's /chat, at the boundary: ``chat['answer']`` is what it
    answers (an exception is raised by the post; None = unreachable, the
    default, so the heuristic-path tests below run the fallback), ``posts``
    and ``minted`` record each turn sent."""
    import core.http_pool
    import core.port_registry
    from integrations.agent_engine import dispatch
    state = {'answer': None, 'posts': [], 'minted': []}

    def fake_post(url, json=None, headers=None, timeout=None, **kw):
        state['posts'].append({'url': url, 'json': json, 'headers': headers})
        answer = state['answer']
        if answer is None:
            raise ConnectionError('no /chat in the unit env')
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return Mock(status_code=status, json=lambda: body, text='')

    def fake_mint(user_id='system_daemon', username=None, role='admin',
                  lane=None, rid=None):
        state['minted'].append({'user_id': user_id, 'role': role})
        return {'Authorization': 'Bearer t'}

    monkeypatch.setattr(core.http_pool, 'pooled_post', fake_post)
    monkeypatch.setattr(core.port_registry, 'get_local_backend_url',
                        lambda: 'http://this-node')
    monkeypatch.setattr(dispatch, '_internal_auth_headers', fake_mint)
    return state


# ── TaskLedger (pure data record) ────────────────────────────────────────

class TestTaskLedger:
    def test_defaults(self):
        led = task_ledger.TaskLedger(user_id='u1')
        assert led.user_id == 'u1'
        assert led.conversation_id == 'nunba'
        assert led.state == 'casual'
        assert led.active_specialist is None
        assert led.history == []

    def test_record_appends(self):
        led = task_ledger.TaskLedger(user_id='u1')
        led.record(state='specialist', prompt='help me',
                   specialist='solar-architect')
        assert led.state == 'specialist'
        assert led.active_specialist == 'solar-architect'
        assert len(led.history) == 1
        assert led.history[0] == {
            'state': 'specialist',
            'prompt': 'help me',
            'specialist': 'solar-architect',
        }

    def test_record_no_decisions(self):
        # Ledger doesn't classify anything — caller passes whatever
        # state it wants and ledger writes it.
        led = task_ledger.TaskLedger(user_id='u1')
        led.record(state='banana', prompt='', specialist=None)
        assert led.state == 'banana'

    def test_history_bounded(self):
        led = task_ledger.TaskLedger(user_id='u1', max_history=3)
        for i in range(10):
            led.record(state='casual', prompt=f"msg {i}")
        assert len(led.history) == 3
        assert led.history[-1]['prompt'] == 'msg 9'

    def test_to_metadata(self):
        led = task_ledger.TaskLedger(user_id='u1')
        led.record(state='specialist', prompt='', specialist='marius')
        assert led.to_metadata() == {
            'state': 'specialist', 'specialist': 'marius'}


class TestGetOrCreate:
    def test_singleton_per_user(self):
        a = task_ledger.get_or_create('u1')
        b = task_ledger.get_or_create('u1')
        assert a is b

    def test_separate_per_conversation(self):
        a = task_ledger.get_or_create('u1', conversation_id='nunba')
        b = task_ledger.get_or_create('u1', conversation_id='nunba:work')
        assert a is not b

    def test_reset(self):
        led = task_ledger.get_or_create('u1')
        led.record(state='specialist', specialist='X')
        task_ledger.reset('u1')
        led2 = task_ledger.get_or_create('u1')
        assert led2.state == 'casual'
        assert led2 is not led


# ── morphable_agent._match_specialist (delegates to agentic_router) ──────

class TestMatchSpecialist:
    def test_returns_none_when_router_unavailable(self):
        # Default test env has no LLM keys → agentic_router falls
        # through to None.  _match_specialist should propagate that.
        result = morphable_agent._match_specialist("hello")
        assert result is None

    def test_returns_none_for_empty(self):
        assert morphable_agent._match_specialist("") is None
        assert morphable_agent._match_specialist(None) is None

    def test_uses_router_when_available(self):
        # Patch find_matching_agent to simulate a successful match.
        with patch('integrations.agentic_router.find_matching_agent') as m:
            m.return_value = {'name': 'solar-architect', 'agent_id': 42}
            assert morphable_agent._match_specialist(
                "anything") == 'solar-architect'
            m.assert_called_once()

    def test_uses_agent_id_when_name_missing(self):
        with patch('integrations.agentic_router.find_matching_agent') as m:
            m.return_value = {'agent_id': 7}
            assert morphable_agent._match_specialist("x") == '7'


# ── Rotation policy ──────────────────────────────────────────────────────

class TestRotationForState:
    def test_casual(self):
        assert morphable_agent._rotation_for_state(
            'casual', '') == morphable_agent.PERSONA_CHAT_INSTRUCTOR

    def test_specialist_marker(self):
        assert morphable_agent._rotation_for_state(
            'specialist', '') == '__specialist__'

    def test_returning(self):
        assert morphable_agent._rotation_for_state(
            'returning',
            'solar-architect') == morphable_agent.PERSONA_CHAT_INSTRUCTOR

    def test_unknown_falls_back(self):
        # Unknown state → chat_instructor (safe default).
        assert morphable_agent._rotation_for_state(
            'whatever', '') == morphable_agent.PERSONA_CHAT_INSTRUCTOR


# ── make_speaker_selection callback ──────────────────────────────────────

class _FakeAgent:
    def __init__(self, name):
        self.name = name


class _FakeGroupChat:
    def __init__(self, names):
        self.agents = [_FakeAgent(n) for n in names]


class TestSpeakerSelection:
    def test_casual_returns_chat_instructor(self):
        led = task_ledger.TaskLedger(user_id='u1')
        select = morphable_agent.make_speaker_selection(led)
        chat = _FakeGroupChat([
            morphable_agent.PERSONA_CHAT_INSTRUCTOR,
            morphable_agent.PERSONA_ASSISTANT,
        ])
        chosen = select(_FakeAgent(''), chat)
        assert chosen.name == morphable_agent.PERSONA_CHAT_INSTRUCTOR

    def test_specialist_routes_to_named(self):
        led = task_ledger.TaskLedger(user_id='u1')
        led.record(state='specialist', specialist='solar-architect')
        select = morphable_agent.make_speaker_selection(led)
        chat = _FakeGroupChat([
            morphable_agent.PERSONA_CHAT_INSTRUCTOR,
            'solar-architect',
        ])
        chosen = select(_FakeAgent('chat_instructor'), chat)
        assert chosen.name == 'solar-architect'

    def test_specialist_missing_falls_back(self):
        led = task_ledger.TaskLedger(user_id='u1')
        led.record(state='specialist', specialist='not-registered')
        select = morphable_agent.make_speaker_selection(led)
        chat = _FakeGroupChat([
            morphable_agent.PERSONA_CHAT_INSTRUCTOR,
        ])
        chosen = select(_FakeAgent(''), chat)
        assert chosen.name == morphable_agent.PERSONA_CHAT_INSTRUCTOR


# ── End-to-end dispatch (heuristic fallback) ─────────────────────────────

class TestDispatchMorphableTurn:
    def test_casual_default(self):
        reply, meta = morphable_agent.dispatch_morphable_turn(
            'u-casual', "hello")
        assert meta['state'] == 'casual'
        assert meta['specialist'] is None
        assert meta['persona'] == morphable_agent.PERSONA_CHAT_INSTRUCTOR
        assert 'chat_instructor' in reply

    def test_specialist_routes_via_router(self):
        with patch('integrations.agentic_router.find_matching_agent') as m:
            m.return_value = {'name': 'solar-architect'}
            reply, meta = morphable_agent.dispatch_morphable_turn(
                'u-spec', "what tilt is Saturn at?")
        assert meta['state'] == 'specialist'
        assert meta['specialist'] == 'solar-architect'
        assert meta['persona'] == 'solar-architect'
        assert 'solar-architect' in reply

    def test_returning_after_specialist(self):
        # First turn matches specialist
        with patch('integrations.agentic_router.find_matching_agent') as m:
            m.return_value = {'name': 'solar-architect'}
            morphable_agent.dispatch_morphable_turn(
                'u-return', "Saturn?")
        # Second turn — router returns no match → we should land in
        # 'returning' (not 'casual') because we were in 'specialist'.
        with patch('integrations.agentic_router.find_matching_agent') as m:
            m.return_value = None
            reply, meta = morphable_agent.dispatch_morphable_turn(
                'u-return', "thanks")
        assert meta['state'] == 'returning'
        assert meta['persona'] == morphable_agent.PERSONA_CHAT_INSTRUCTOR

    def test_ledger_records_each_turn(self):
        morphable_agent.dispatch_morphable_turn('u-led', "first")
        morphable_agent.dispatch_morphable_turn('u-led', "second")
        led = task_ledger.get_or_create('u-led')
        assert len(led.history) == 2


# ── Live reply via the canonical /chat brain (#115) ──────────────────────

class TestDispatchLiveReply:
    """The reply comes from this node's own assistant on its /chat when it
    answers; the heuristic is only the fail-safe fallback."""

    def test_uses_chat_reply_when_available(self, chat):
        """FAILS BEFORE THE FIX: the turn went to localhost:6777 (the desktop
        serves :5000) as prompt 8888, with no 'text' key, no token and no
        request id."""
        chat['answer'] = (200, {'response': "Here's the real answer."})
        reply, meta = morphable_agent.dispatch_morphable_turn(
            'u-live', "weather?")
        assert reply == "Here's the real answer."      # real reply, not heuristic
        assert len(chat['posts']) == 1
        sent = chat['posts'][0]
        assert sent['url'] == 'http://this-node/chat'
        body = sent['json']
        # This node's own assistant, asked as the person, words verbatim.
        assert body['prompt_id'] is None
        assert body['user_id'] == 'u-live'
        assert body['prompt'] == body['text'] == "weather?"
        assert body['create_agent'] is False
        assert body['media_mode'] == 'text'
        from integrations.agent_engine.dispatch import is_genuine_user_request
        assert is_genuine_user_request(body['request_id'])
        assert chat['minted'] == [{'user_id': 'u-live', 'role': 'user'}]
        assert sent['headers'] == {'Authorization': 'Bearer t'}

    def test_reads_the_bundled_desktops_text_answer(self, chat):
        chat['answer'] = (200, {'text': 'From the desktop.'})
        reply, _ = morphable_agent.dispatch_morphable_turn('u-desk', "hello")
        assert reply == 'From the desktop.'

    def test_falls_back_to_heuristic_on_no_answer(self, chat):
        chat['answer'] = (503, {'error': 'busy'})
        reply, _ = morphable_agent.dispatch_morphable_turn('u-none', "hello")
        assert 'chat_instructor' in reply              # no answer -> heuristic

    def test_falls_back_to_heuristic_on_error(self, chat):
        chat['answer'] = RuntimeError('boom')
        reply, _ = morphable_agent.dispatch_morphable_turn('u-err', "hello")
        assert 'chat_instructor' in reply              # error -> heuristic, no raise

    def test_a_failure_notice_falls_back(self, chat):
        """A /chat answer that says it failed is no reply (chat_turn_answer)."""
        chat['answer'] = (200, {'text': 'Your local AI is busy with another '
                                        'task right now.',
                                'error': 'local_llm_starting', 'success': False})
        reply, _ = morphable_agent.dispatch_morphable_turn('u-busy', "hello")
        assert 'busy' not in reply
        assert 'chat_instructor' in reply

    def test_empty_chat_reply_falls_back(self, chat):
        chat['answer'] = (200, {'response': ''})
        reply, _ = morphable_agent.dispatch_morphable_turn('u-blank', "hello")
        assert 'chat_instructor' in reply

    def test_a_message_kept_for_the_running_turn_gets_no_second_answer(self, chat):
        """Owner 2026-12-15, review rv_kept F2: /chat kept the message for the
        turn it is still answering (no words, `kept` true).  Its answer comes
        with that turn, so the heuristic must not answer it a second time."""
        chat['answer'] = (200, {'text': '', 'response': '', 'kept': True})
        reply, meta = morphable_agent.dispatch_morphable_turn('u-kept', "and one more")
        assert reply == ''
        assert meta.get('kept') is True


# ── Conversation handle matching ─────────────────────────────────────────

class TestIsNunbaConversation:
    def test_canonical(self):
        assert morphable_agent.is_nunba_conversation('nunba')

    def test_per_user_variant(self):
        assert morphable_agent.is_nunba_conversation('nunba:u1')
        assert morphable_agent.is_nunba_conversation('nunba:42')

    def test_not_nunba(self):
        assert not morphable_agent.is_nunba_conversation('abc-123')
        assert not morphable_agent.is_nunba_conversation('')
        assert not morphable_agent.is_nunba_conversation(None)
