"""A notification's tap opens the chat of the agent it is about.

Owner 2026-12-10: "on clicking the notifications the deep link is working?
I see only grid view activity".  Measured on the tablet the same day: the
"HART - You have a new notification" banners came from this node's
DeliveryTracker (one per unconfirmed message, eight in one second at
20:07:56 IST, relayed 10 s apart), and their data named no agent, so the
tap opened the app's grid.  A consent ask's push named no agent either.

The phone opens an agent's chat from the push's ``prompt_id``
(PersonAskSurface.chatIntent) and a consent card's agent from ``agent_id``
(ConsentOverlayService.EXTRA_AGENT_ID), so these pushes now carry them, and
a burst of unconfirmed messages for one agent rings once.
"""

import time
from unittest.mock import MagicMock

import pytest

from core.peer_link import local_subscribers
from core.peer_link.local_subscribers import DeliveryTracker, _DELIVERY_TTL


def _expired(tracker, key, *, user='10202', prompt_id=None):
    """Track a message the way publish_async's confirmation copy does, then
    age it past the TTL."""
    data = {'request_id': key, 'topic_name': f'com.hertzai.pupit.{user}',
            'user_id': user, 'confirmation': False}
    if prompt_id is not None:
        data['prompt_id'] = prompt_id
    tracker.on_confirmation_message('task.confirmation', data)
    tracker._pending[key]['timestamp'] = time.time() - (_DELIVERY_TTL + 5)


def _one_sweep(monkeypatch, tracker):
    """Run the real cleanup loop for exactly one tick; return the push mock."""
    push = MagicMock()
    tracker._running = True
    monkeypatch.setattr(local_subscribers, 'should_yield_to_user', lambda: False)

    def _stop(_s):
        tracker._running = False
    monkeypatch.setattr(local_subscribers.time, 'sleep', _stop)
    monkeypatch.setattr('core.platform.events.emit_event', MagicMock())
    monkeypatch.setattr('core.fcm_sync.send_fcm_push', push)
    tracker._cleanup_loop()
    return push


def test_an_unconfirmed_agent_message_pushes_with_its_agent(monkeypatch):
    tracker = DeliveryTracker()
    _expired(tracker, 'r1', prompt_id=77)
    push = _one_sweep(monkeypatch, tracker)
    push.assert_called_once()
    assert push.call_args.kwargs['data']['prompt_id'] == '77'


def test_a_burst_for_one_agent_rings_once(monkeypatch):
    """Eight unconfirmed messages of one turn are one banner, not eight."""
    tracker = DeliveryTracker()
    for i in range(8):
        _expired(tracker, f'r{i}', prompt_id='77')
    push = _one_sweep(monkeypatch, tracker)
    assert push.call_count == 1
    assert push.call_args.kwargs['data']['prompt_id'] == '77'
    assert not tracker._pending


def test_two_agents_ring_once_each_naming_their_own(monkeypatch):
    tracker = DeliveryTracker()
    _expired(tracker, 'a1', prompt_id='77')
    _expired(tracker, 'a2', prompt_id='77')
    _expired(tracker, 'b1', prompt_id='88')
    push = _one_sweep(monkeypatch, tracker)
    named = sorted(c.kwargs['data'].get('prompt_id') for c in push.call_args_list)
    assert named == ['77', '88']


@pytest.mark.parametrize('nobody', [None, '', 0, '0', 'None'])
def test_a_message_naming_no_agent_names_none(monkeypatch, nobody):
    """No agent is ever guessed: the push says none (the tap opens the app)."""
    tracker = DeliveryTracker()
    _expired(tracker, 'r1', prompt_id=nobody)
    push = _one_sweep(monkeypatch, tracker)
    push.assert_called_once()
    assert 'prompt_id' not in push.call_args.kwargs['data']


def test_two_people_never_share_a_push(monkeypatch):
    tracker = DeliveryTracker()
    _expired(tracker, 'r1', user='10202', prompt_id='77')
    _expired(tracker, 'r2', user='10303', prompt_id='77')
    push = _one_sweep(monkeypatch, tracker)
    assert sorted(c.args[0] for c in push.call_args_list) == ['10202', '10303']


def test_the_consent_push_names_the_asking_agent():
    from integrations.social.consent_service import consent_prompt_push
    push = consent_prompt_push({'user_id': '10202', 'consent_type': 'credential',
                                'agent_id': '77', 'agent_name': 'Vijai'}, 'r1')
    assert push['data']['agent_id'] == '77'
    assert push['data']['prompt_id'] == '77'


@pytest.mark.parametrize('nobody', [None, '', '0', 'None'])
def test_a_consent_push_of_no_known_agent_names_none(nobody):
    from integrations.social.consent_service import consent_prompt_push
    push = consent_prompt_push({'user_id': '10202', 'consent_type': 'credential',
                                'agent_id': nobody}, 'r1')
    assert 'agent_id' not in push['data']
    assert 'prompt_id' not in push['data']


def test_one_agent_id_rule_serves_both():
    """The tracker (core) and the consent ask (integrations) read an agent
    id by the one rule; core may not import integrations, so it lives in
    core and consent_service keeps its name for its callers."""
    from core import constants
    from integrations.social import consent_service
    assert consent_service.known_agent_id is constants.known_agent_id


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
