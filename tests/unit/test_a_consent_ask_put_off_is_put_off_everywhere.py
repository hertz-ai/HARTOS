"""A consent or credential ask put off on one surface is put off on every
surface, is not sent again while it is put off, and comes back on every
surface when the period ends.

Owner, 2026-12-10: "Later means at all places" (the whole ruling is quoted in
test_later_on_one_surface_is_later_everywhere).  Before: the consent card's
"Not now" on the desktop and the X on the phone's consent card put the card
off on that surface only, and an agent's gate polling for the answer sent it
again within seconds.

The door: POST /api/social/consent/later {request_id}, the ask's row id, as
its push carries it.  Only the ask's own person, only while it is open.

Real: request_credential, ConsentService, the consent blueprint, the fan-out
(person_ask.put_off_everywhere, realtime.on_notification).  Recorded at their
far ends: WAMP publish, SSE, the Firebase send, and consent_service._emit
(the ``world`` fixture).  The end of the period is called by the test.
"""
import os
import sys

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..')))

import pytest  # noqa: E402

from tests.unit.test_the_phone_answers_a_credential_ask import (  # noqa: E402,F401 (fixtures)
    ASK, OWNER, _pushed_request_id, phone, world)
from tests.unit.test_an_agents_credential_ask_is_dropped_everywhere import (  # noqa: E402,F401
    legs)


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


def _put_off(out, rid):
    """How many times each leg carried the Later of ask ``rid``."""
    return {
        'wamp': sum(1 for topic, d, uid in out['wamp']
                    if topic == 'chat.social' and uid == OWNER
                    and d.get('type') == 'ask.later' and d.get('ask_id') == rid),
        'sse': sum(1 for kind, d, uid in out['sse']
                   if kind == 'notification' and uid == OWNER
                   and d.get('type') == 'ask.later' and d.get('ask_id') == rid),
        'push': sum(1 for uid, title, body, d in out['push']
                    if uid == OWNER and not title and not body
                    and d.get('type') == 'ask.later' and d.get('request_id') == rid),
    }


def _sent(world, rid):
    """The sends of ask ``rid`` (consent_service._emit, recorded)."""
    return [m for t, _d, m in world
            if t == 'consent.request' and m == f'consent.request:{rid}']


def _file():
    from hartos.ai_key_vault import request_credential
    request_credential(ASK, agent_id='42')


def test_put_off_on_one_surface_it_is_put_off_on_every_surface(world, phone, legs, later_ends):
    _file()
    rid = _pushed_request_id(world)

    resp = phone('/later', {'request_id': rid})

    assert resp.status_code == 200
    assert resp.get_json()['data']['later_until'] > 0
    assert _put_off(legs, rid) == {'wamp': 1, 'sse': 1, 'push': 1}


def test_it_is_sent_again_only_when_its_later_ends(world, phone, legs, later_ends, monkeypatch):
    from integrations.social import realtime
    _file()
    rid = _pushed_request_id(world)
    assert phone('/later', {'request_id': rid}).status_code == 200
    sent = len(_sent(world, rid))
    forgotten = []
    monkeypatch.setattr(realtime, 'forget_push', lambda msg_id: forgotten.append(msg_id))

    # The agent asks again while it is put off: nothing is sent.
    _file()
    assert len(_sent(world, rid)) == sent

    later_ends[0][1]()

    # Sent again under the same id, and the phone may be rung again.
    assert len(_sent(world, rid)) == sent + 1
    assert f'consent.request:{rid}' in forgotten


def test_answered_while_put_off_it_does_not_come_back(world, phone, legs, later_ends):
    _file()
    rid = _pushed_request_id(world)
    assert phone('/later', {'request_id': rid}).status_code == 200
    assert phone('/decline', {'request_id': rid}).status_code == 200
    sent = len(_sent(world, rid))

    later_ends[0][1]()

    assert len(_sent(world, rid)) == sent


def test_nobody_else_can_put_off_the_owners_ask(world, phone, legs, later_ends):
    _file()
    rid = _pushed_request_id(world)

    resp = phone('/later', {'request_id': rid}, who='stranger')

    assert resp.status_code == 404
    assert _put_off(legs, rid) == {'wamp': 0, 'sse': 0, 'push': 0}
    assert later_ends == []


def test_an_answered_ask_cannot_be_put_off(world, phone, legs, later_ends):
    _file()
    rid = _pushed_request_id(world)
    assert phone('/decline', {'request_id': rid}).status_code == 200

    assert phone('/later', {'request_id': rid}).status_code == 404
    assert later_ends == []


def test_a_phone_that_reads_the_ask_learns_when_its_later_ends(world, phone, legs, later_ends):
    # A phone offline when Later was pressed reads the ask by its id
    # (GET /consent?request_id=) and keeps it put off until the same moment.
    from integrations.social.consent_api import _ask_to_dict
    from integrations.social.models import UserConsent, db_session
    _file()
    rid = _pushed_request_id(world)
    until = phone('/later', {'request_id': rid}).get_json()['data']['later_until']

    with db_session(commit=False) as db:
        row = db.query(UserConsent).filter_by(id=rid).first()
        assert _ask_to_dict(row)['later_until'] == until
