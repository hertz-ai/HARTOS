"""Later on one surface puts the ask off on every surface, and it comes back
on every surface when the period ends.

Owner, 2026-12-10: "dismissing in one place shd dismiss that notification in
all places? Later means at all places, allowing means it's allowed and
dmissed from other places? notification state shd be persistent with
evntually consistency so that even when not connected to innternet they can
sync later".

Before: Later was each surface's own (Nunba AgentOverlay ASK_LATER_MS,
Android PersonAskSurface.LATER_MS, the phone consent card's X), so the
desktop card and the phone banner stayed up when Later was pressed on the
other, and a phone that came back online never learned it.

Now Later is a verb of the node that asked, for both kinds of ask: an
agent's question (POST /api/agent/approval {ask_id, later: true}) and a
consent or credential ask (POST /api/social/consent/later {request_id}).
The node tells every surface (``ask.later`` on the person's topic and SSE,
and a data-only push the phone queues while it is offline), sends the ask
again on every surface when the period ends if it is still open, and does
not send it again meanwhile.

Real: person_ask, ConsentService, the consent blueprint, realtime fan-out.
Recorded at their far ends: WAMP publish, SSE, Firebase send, the card push.
The end of the period is called by the test (person_ask._after).
"""
import os
import sys

os.environ.setdefault('HEVOLVE_DB_PATH', ':memory:')
sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..')))

import pytest  # noqa: E402

from tests.unit.test_person_ask import (  # noqa: E402,F401 (fixtures)
    _ask, _no_open_asks, legs)


@pytest.fixture
def later_ends(monkeypatch):
    """The end of each Later, called by the test instead of a timer."""
    from integrations.agent_engine import person_ask
    due = []
    monkeypatch.setattr(person_ask, '_after', lambda seconds, fn: due.append((seconds, fn)))
    with person_ask._lock:
        person_ask._later.clear()
    yield due
    with person_ask._lock:
        person_ask._later.clear()


def _later_events(legs, ask_id):
    return [d for t, d, _u in legs['events']
            if t == 'chat.social' and d.get('type') == 'ask.later'
            and d.get('ask_id') == ask_id]


def _later_pushes(legs, ask_id):
    return [d for _u, title, body, d in legs['pushes']
            if not title and not body and d.get('type') == 'ask.later'
            and d.get('request_id') == ask_id]


def _banners(legs, ask_id):
    return [d for _u, title, _b, d in legs['pushes']
            if title and d.get('ask_id') == ask_id]


# -- an agent's question ------------------------------------------------------

def test_later_on_one_surface_puts_the_ask_off_on_every_surface(legs, later_ends):
    from integrations.agent_engine import person_ask
    ask_id = _ask()['ask_id']

    body, status = person_ask.later_ask(ask_id, '10202')

    assert status == 200
    until = body['later_until']
    assert until > 0
    # The live surfaces (the person's topic) and the phone (a data-only push,
    # which Firebase keeps for a phone that is offline) both hear it, once,
    # with the moment it ends.
    events = _later_events(legs, ask_id)
    assert len(events) == 1 and events[0]['until'] == until
    assert [p['until'] for p in _later_pushes(legs, ask_id)] == [str(until)]
    # Put off is not answered: the agent still waits on it.
    assert person_ask.ask_state(ask_id, '10202')['status'] == 'open'
    assert len(later_ends) == 1 and later_ends[0][0] == person_ask.LATER_S


def test_only_the_person_asked_may_put_it_off(legs, later_ends):
    from integrations.agent_engine import person_ask
    ask_id = _ask()['ask_id']

    _body, status = person_ask.later_ask(ask_id, '777')

    assert status == 403
    assert _later_events(legs, ask_id) == [] and later_ends == []


def test_an_answered_ask_cannot_be_put_off(legs, later_ends):
    from integrations.agent_engine import person_ask
    ask_id = _ask(component={'type': 'approval', 'action': 'post',
                             'description': 'Post it?'})['ask_id']
    assert person_ask.answer_ask(ask_id, {'decision': 'approve'}, '10202')[1] == 200

    _body, status = person_ask.later_ask(ask_id, '10202')

    assert status == 409
    assert _later_events(legs, ask_id) == []


def test_when_the_later_ends_the_ask_comes_back_on_every_surface(legs, later_ends):
    from integrations.agent_engine import person_ask
    ask_id = _ask()['ask_id']
    cards, banners = len(legs['cards']), len(_banners(legs, ask_id))
    person_ask.later_ask(ask_id, '10202')

    later_ends[0][1]()
    from tests.unit.test_person_ask import _settle
    _settle()

    # The card again on the live surfaces, and the phone rung again.
    assert len(legs['cards']) == cards + 1
    assert legs['cards'][-1][1]['ask_id'] == ask_id
    assert len(_banners(legs, ask_id)) == banners + 1
    assert person_ask.put_off_until(ask_id) is None


def test_an_ask_answered_while_put_off_does_not_come_back(legs, later_ends):
    from integrations.agent_engine import person_ask
    ask_id = _ask(component={'type': 'approval', 'action': 'post',
                             'description': 'Post it?'})['ask_id']
    person_ask.later_ask(ask_id, '10202')
    cards = len(legs['cards'])
    assert person_ask.answer_ask(ask_id, {'decision': 'approve'}, '10202')[1] == 200

    later_ends[0][1]()

    assert len(legs['cards']) == cards
    assert person_ask.put_off_until(ask_id) is None


def test_a_later_pressed_again_ends_only_at_its_own_time(legs, later_ends):
    from integrations.agent_engine import person_ask
    ask_id = _ask()['ask_id']
    person_ask.later_ask(ask_id, '10202')
    person_ask.later_ask(ask_id, '10202')
    cards = len(legs['cards'])

    later_ends[0][1]()          # the first Later's end: superseded

    assert len(legs['cards']) == cards
    later_ends[1][1]()
    assert len(legs['cards']) == cards + 1


def test_the_approval_door_takes_later(legs, later_ends, monkeypatch):
    from integrations.agent_engine import person_ask
    ask_id = _ask()['ask_id']
    monkeypatch.setattr(person_ask, '_caller', lambda req: '10202')

    body, status = person_ask.answer_from_request(object(), {'ask_id': ask_id, 'later': True})

    assert status == 200 and body['later_until'] > 0
    assert person_ask.ask_state(ask_id, '10202')['status'] == 'open'


def test_a_phone_that_reads_the_ask_learns_it_is_put_off(legs, later_ends):
    # A phone that was offline when Later was pressed reads the ask when its
    # banner is tapped, and keeps it put off until the same moment.
    from integrations.agent_engine import person_ask
    ask_id = _ask()['ask_id']
    until = person_ask.later_ask(ask_id, '10202')[0]['later_until']

    card, status = person_ask.read_ask(ask_id, '10202')

    assert status == 200 and card['later_until'] == until


def test_central_relays_the_later_to_a_phone():
    # A desktop with no Firebase credential hands its pushes to central;
    # central carries this data-only push too (chatbot_pipeline relay_push
    # DATA_ONLY_PUSH_TYPES), as it carries ask.answered.
    from core.fcm_sync import relay_carries
    assert relay_carries('', '', {'type': 'ask.later', 'request_id': 'x'})
