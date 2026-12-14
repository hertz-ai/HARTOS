"""A request to connect a channel shows the owner that channel's connect card.

LIVE 2026-12-10 12:31Z, installed Nunba #40, owner 10202 on the default
agent (request e97be839-discord-1796905865).  The owner asked for a Discord
post.  The draft classifier answered channel_connect='discord' at confidence
0.95, and the dispatcher's actionable-intent guard handed the turn on
(delegate='local').  The /chat route read only the delegate, so the turn went
to get_ans as a casual turn, and there the 0.8B picked Computer_Action: it ran
`start discord` again and again on the desktop.  Connect_Channel never ran, no
card reached any device, and the reply said "You just provided the Discord
bot token!".

The classifier's channel_connect flag "routes the turn to the Connect_Channel
tool" (its own prompt, speculative_dispatcher).  The route now does that: a
trusted flag naming a channel this node is not running runs the
Connect_Channel handler, which sends the channel's card (form, sign-in or
pairing) to the owner's devices, and the reply says what it did.  A channel
already up is left to the normal turn: register_channel, called with no
settings, would overwrite its saved ones.

The handler's form branch now says the card was sent only when Liquid UI
accepted it; before, it returned register_channel's "registered with partial
config ... Complete setup in the Channels page." beside the card.

Each route test drives the real /chat handler (the harness of
tests/unit/test_a_declined_turn_holds_on_every_chat_path.py) with the draft
dispatcher and the handler under the test's control.
"""
import os
import sys
import tempfile

os.environ['HEVOLVE_DB_PATH'] = ':memory:'
os.environ.setdefault('HEVOLVE_CACHE_DIR', tempfile.mkdtemp())

from unittest.mock import MagicMock, patch  # noqa: E402

import pytest  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

PLAIN = 'get_ans answered this turn.'
CARD_SENT = 'To connect Discord, enter the Bot Token on the card I just sent.'

# The envelope the dispatcher returned at 12:31Z, after its guard.
LIVE_DRAFT = {
    'response': 'Let me check that for you...',
    'speculation_id': 'live-1231',
    'draft_model': 'qwen3.5-0.8b-draft',
    'delegate': 'local',
    'draft_confidence': 0.95,
    'is_correction': False,
    'is_casual': True,
    'is_create_agent': False,
    'channel_connect': 'discord',
    'language_change': '',
    'expert_pending': False,
    'escalation_reason': 'actionable_intent',
}


@pytest.fixture(scope='module')
def hie():
    import hart_intelligence_entry  # noqa: TID251 (the /chat handler under test)
    return hart_intelligence_entry


@pytest.fixture(autouse=True)
def _a_turn_that_allows_everything(hie):
    yield
    setter = getattr(hie.thread_local_data, 'set_agent_tools', None)
    if setter is not None:
        setter(True)
    hie.thread_local_data.clear_creation_flags()
    hie.thread_local_data.clear_agentic_flags()


class _Adapter:
    def __init__(self, status):
        self._status = status

    def get_status(self):
        return self._status


def _channels(monkeypatch, running=None):
    """The live channel registry, holding ``running``: {name: status}."""
    import integrations.channels.registry as reg
    adapters = {k: _Adapter(v) for k, v in (running or {}).items()}
    fake = MagicMock()
    fake.get.side_effect = adapters.get
    monkeypatch.setattr(reg, 'get_registry', lambda: fake)


def _body(**fields):
    body = {'user_id': '10202', 'prompt': 'post hello world on discord',
            'prompt_id': None, 'request_id': 'connect-r1',
            'preferred_lang': 'en'}
    body.update(fields)
    return body


def _chat(hie, monkeypatch, draft, body=None):
    """POST to the real /chat with ``draft`` as the dispatcher's answer.
    Returns (status, json, seen): ``seen`` counts get_ans and records what
    the Connect_Channel handler was called with."""
    from integrations.social import chat_messages as _cm

    monkeypatch.setenv('HEVOLVE_DRAFT_FIRST', '1')
    monkeypatch.setitem(hie.app.config, 'PROPAGATE_EXCEPTIONS', True)
    monkeypatch.setattr(hie, '_persist_language', lambda *a, **k: None)
    monkeypatch.setattr(hie, '_cleanup_stale_agents', lambda: None)
    monkeypatch.setattr(hie, '_tts_synthesize_and_publish', lambda *a, **k: None)
    monkeypatch.setattr(_cm, 'persist_and_publish_async', lambda *a, **k: None)
    monkeypatch.setattr(hie, 'publish_async', lambda *a, **k: None)
    monkeypatch.setattr(hie, '_http_crossbar_publish', lambda *a, **k: None)
    monkeypatch.setattr(hie, '_tune_resonance_after_chat', lambda *a, **k: {})
    seen = {'get_ans': 0, 'connect': []}

    def fake_get_ans(*a, **k):
        seen['get_ans'] += 1
        return PLAIN

    def fake_connect(text):
        seen['connect'].append(text)
        return CARD_SENT

    monkeypatch.setattr(hie, 'get_ans', fake_get_ans)
    monkeypatch.setattr(hie, '_handle_connect_channel_tool', fake_connect)
    dispatcher = MagicMock()
    dispatcher.dispatch_draft_first.return_value = dict(draft)
    with patch('integrations.agent_engine.speculative_dispatcher.'
               'get_speculative_dispatcher', return_value=dispatcher):
        r = hie.app.test_client().post('/chat', json=body or _body())
    return r.status_code, (r.get_json() or {}), seen, dispatcher


# --------------------------------------------------------------------------
# the route
# --------------------------------------------------------------------------

def test_the_live_discord_turn_runs_connect_channel_and_says_so(hie, monkeypatch):
    _channels(monkeypatch, running={})
    status, reply, seen, dispatcher = _chat(hie, monkeypatch, LIVE_DRAFT)
    assert status == 200, reply
    assert seen['connect'] == ['discord'], seen
    assert seen['get_ans'] == 0, seen
    assert reply.get('response') == CARD_SENT, reply
    # The reply is final: no background expert runs the same turn again.
    dispatcher.schedule_expert_for_draft.assert_not_called()


@pytest.mark.parametrize('up', ['CONNECTED', 'CONNECTING', 'RATE_LIMITED'])
def test_a_channel_that_is_up_is_left_to_the_normal_turn(hie, monkeypatch, up):
    """Up is the set api_channels calls healthy: connected, an attempt still
    in flight, or connected and throttled.  Connecting it again would
    rebuild a live adapter and overwrite its saved settings."""
    from integrations.channels.base import ChannelStatus
    _channels(monkeypatch, running={'discord': getattr(ChannelStatus, up)})
    status, reply, seen, _ = _chat(hie, monkeypatch, LIVE_DRAFT)
    assert status == 200, reply
    assert seen['connect'] == [], seen
    assert seen['get_ans'] == 1 and reply.get('response') == PLAIN, (seen, reply)


def test_a_start_still_being_watched_is_not_connected_again(hie, monkeypatch):
    """Only Discord reports CONNECTING; for the rest, a start still being
    watched (agent_tools.start_verdict) is what says it is mid-connect."""
    import integrations.channels.agent_tools as agent_tools
    _channels(monkeypatch, running={})
    monkeypatch.setattr(
        agent_tools, 'start_verdict',
        lambda ch, account=None: ({'state': agent_tools.START_WATCHING}
                                  if ch == 'discord' else None))
    status, reply, seen, _ = _chat(hie, monkeypatch, LIVE_DRAFT)
    assert status == 200, reply
    assert seen['connect'] == [], seen


def test_a_channel_that_failed_is_asked_for_again(hie, monkeypatch):
    from integrations.channels.base import ChannelStatus
    _channels(monkeypatch, running={'discord': ChannelStatus.ERROR})
    status, reply, seen, _ = _chat(hie, monkeypatch, LIVE_DRAFT)
    assert status == 200, reply
    assert seen['connect'] == ['discord'], seen


@pytest.mark.parametrize('flag', ['', 'none', 'myspace'])
def test_no_channel_or_an_unknown_one_is_not_connected(hie, monkeypatch, flag):
    _channels(monkeypatch, running={})
    draft = dict(LIVE_DRAFT, channel_connect=flag)
    status, reply, seen, _ = _chat(hie, monkeypatch, draft)
    assert status == 200, reply
    assert seen['connect'] == [], seen
    assert seen['get_ans'] == 1, seen


def test_an_unsure_classifier_is_not_acted_on(hie, monkeypatch):
    _channels(monkeypatch, running={})
    draft = dict(LIVE_DRAFT, draft_confidence=0.5)
    status, reply, seen, _ = _chat(hie, monkeypatch, draft)
    assert status == 200, reply
    assert seen['connect'] == [], seen


def test_a_turn_that_declined_agent_work_is_not_connected(hie, monkeypatch):
    _channels(monkeypatch, running={})
    status, reply, seen, _ = _chat(hie, monkeypatch, LIVE_DRAFT,
                                   body=_body(agent_tools=False))
    assert status == 200, reply
    assert seen['connect'] == [], seen


# --------------------------------------------------------------------------
# the handler's form branch
# --------------------------------------------------------------------------

_PARTIAL = ("Discord registered with partial config. Missing: ['bot_token']. "
            "Complete setup in the Channels page.")


def _handler(hie, monkeypatch, accepted):
    """Run the real Connect_Channel handler for 'discord' with
    register_channel answering ``_PARTIAL`` and a Liquid UI service that
    accepts the card (``accepted``) or refuses it.  Returns (text, cards)."""
    import core.platform.registry as platform_registry
    import integrations.channels.agent_tools as agent_tools

    monkeypatch.delenv('HARTOS_OAUTH_CLIENT_DISCORD', raising=False)
    monkeypatch.setattr(agent_tools, 'build_channel_tool_closures',
                        lambda ctx: [('register_channel', '',
                                      lambda ch, cfg: _PARTIAL)])
    cards = []

    class _LUI:
        def agent_ui_update(self, agent_id, component, user_id=None):
            cards.append(component)
            return accepted

    services = MagicMock()
    services.get_or_none.side_effect = (
        lambda name: _LUI() if name == 'LiquidUIService' else None)
    monkeypatch.setattr(platform_registry, 'get_registry', lambda: services)
    hie.thread_local_data.set_user_id('10202')
    return hie._handle_connect_channel_tool('discord'), cards


def test_the_handler_names_the_card_it_sent(hie, monkeypatch):
    text, cards = _handler(hie, monkeypatch, accepted=True)
    assert [c['type'] for c in cards] == ['form'], cards
    assert cards[0]['action'] == '/api/social/channels/discord/connect'
    assert text == CARD_SENT, text


def test_a_refused_card_is_never_claimed(hie, monkeypatch):
    text, cards = _handler(hie, monkeypatch, accepted=False)
    assert [c['type'] for c in cards] == ['form'], cards
    assert text == _PARTIAL, text
