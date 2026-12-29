"""
"Break the ice" on a match: the icebreaker endpoints work for GPS
(ProximityMatch) matches as well as BLE ones, and an approved opener
lands as the first message of the DM between the two people.

Runs on the real migrated schema (a per-test SQLite file) so the DM is
created and posted by ConversationService itself, not a stand-in.
"""
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

_TOKEN = 'TEST-USER-'
A, B, STRANGER = 'u-alice', 'u-bob', 'u-carol'


@pytest.fixture
def env(monkeypatch, tmp_path):
    """encounter_bp on a migrated DB of its own, auth faked to string
    user ids, `conversations` flag on (flip with env.flags)."""
    from integrations.social import auth as auth_mod
    monkeypatch.setattr(auth_mod, "_jwt_manager", False)
    from integrations.social import models as models_mod
    # models resolves its DB once at import; give this test a fresh one.
    db_file = tmp_path / 'social.db'
    monkeypatch.setattr(models_mod, 'DB_PATH', str(db_file))
    monkeypatch.setattr(models_mod, 'DB_URL', f'sqlite:///{db_file}')
    models_mod._engine = None
    models_mod._SessionLocal = None
    from integrations.social import migrations
    from integrations.social.models import get_engine, get_db
    engine = get_engine()
    migrations.run_migrations()

    from integrations.social import realtime
    monkeypatch.setattr(realtime, 'on_notification', lambda *a, **k: None)
    monkeypatch.setattr(realtime, 'publish_event', lambda *a, **k: None)

    def _fake_user(token):
        if not isinstance(token, str) or not token.startswith(_TOKEN):
            return None, None
        uid = token[len(_TOKEN):]
        return (SimpleNamespace(id=uid, is_admin=False, is_moderator=False),
                get_db())
    monkeypatch.setattr(auth_mod, '_get_user_from_token', _fake_user)

    flags = {'conversations': True}
    from integrations.social import feature_flags
    monkeypatch.setattr(feature_flags, 'get_flags_for_tenant',
                        lambda db, tid: dict(flags))

    from flask import Flask
    from integrations.social import encounter_api
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(encounter_api.encounter_bp)
    yield SimpleNamespace(client=app.test_client(), db=get_db, flags=flags)
    engine.dispose()
    models_mod._engine = None
    models_mod._SessionLocal = None


def _as(uid):
    return {'Authorization': f'Bearer {_TOKEN}{uid}'}


def _gps_match(env, status='matched', encounter=True):
    """A GPS match; a matched one also gets the Encounter row
    ProximityService.reveal_self records when both people reveal."""
    from integrations.social.models import ProximityMatch
    from integrations.social.encounter_service import EncounterService
    db = env.db()
    m = ProximityMatch(
        user_a_id=A, user_b_id=B, lat=12.97, lon=77.59, distance_m=40.0,
        status=status, expires_at=datetime.utcnow() + timedelta(hours=4),
    )
    db.add(m)
    db.commit()
    mid = m.id
    if status == 'matched' and encounter:
        EncounterService.record_encounter(db, A, B, context_type='proximity',
                                          context_id=mid, location_label='Nearby')
        db.commit()
    db.close()
    return mid


def _gps_encounter_payload(env, mid):
    from integrations.social.models import Encounter
    db = env.db()
    try:
        row = db.query(Encounter).filter_by(context_type='proximity',
                                            context_id=mid).one()
        return dict(row.payload or {})
    finally:
        db.close()


def _published(monkeypatch):
    from integrations.social import encounter_api
    seen = []
    monkeypatch.setattr(encounter_api, '_publish_to_topic',
                        lambda topic, payload: seen.append((topic, payload)))
    return seen


def _dm_messages(env):
    from sqlalchemy import text
    from integrations.social.conversation_service import ConversationService
    db = env.db()
    try:
        conv = ConversationService.find_dm(db, A, B)
        if conv is None:
            return None, []
        rows = db.execute(text(
            "SELECT author_id, content FROM messages "
            "WHERE parent_kind='conversation' AND parent_id=:c "
            "ORDER BY created_at"), {'c': conv}).fetchall()
        return conv, [tuple(r) for r in rows]
    finally:
        db.close()


def _post(env, path, body, uid=A):
    return env.client.post(f'/api/social/encounter/icebreaker/{path}',
                           json=body, headers=_as(uid))


def test_gps_match_gets_a_draft(env):
    mid = _gps_match(env)
    r = _post(env, 'draft', {'match_id': mid, 'kind': 'proximity'})
    assert r.status_code == 200, r.get_json()
    data = r.get_json()['data']
    assert data['draft']
    assert len(data['alt_drafts']) == 2
    assert data['conversation_id'] is None  # nothing sent yet


def test_a_draft_names_the_chat_but_not_the_other_persons_id(env):
    """The draft route takes the other person from the draft itself (one
    match lookup) and does not hand their user id to the app."""
    mid = _gps_match(env)
    _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                           'text': 'Hi there'})
    d = _post(env, 'draft', {'match_id': mid, 'kind': 'proximity'})
    data = d.get_json()['data']
    conv_id, _ = _dm_messages(env)
    assert data['conversation_id'] == conv_id
    assert 'peer_user_id' not in data


def test_pending_gps_match_has_no_icebreaker(env):
    # Until both reveal, the match names nobody.
    mid = _gps_match(env, status='revealed_a')
    r = _post(env, 'draft', {'match_id': mid, 'kind': 'proximity'})
    assert r.status_code == 404


def test_gps_icebreaker_becomes_first_dm_message(env):
    mid = _gps_match(env)
    r = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                               'text': 'Hey! Saw you at the cafe.'})
    assert r.status_code == 200, r.get_json()
    data = r.get_json()['data']
    conv_id, msgs = _dm_messages(env)
    assert data['conversation_id'] == conv_id
    assert msgs == [(A, 'Hey! Saw you at the cafe.')]


def test_gps_icebreaker_only_once(env):
    mid = _gps_match(env)
    _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                           'text': 'Hi there'})
    again = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                                   'text': 'Hi again'})
    assert again.status_code == 409
    # And a fresh draft points at the existing chat instead.
    d = _post(env, 'draft', {'match_id': mid, 'kind': 'proximity'})
    conv_id, msgs = _dm_messages(env)
    assert d.get_json()['data']['conversation_id'] == conv_id
    assert len(msgs) == 1


def test_other_side_can_still_break_the_ice(env):
    mid = _gps_match(env)
    _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                           'text': 'Hi Bob'}, uid=A)
    r = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                               'text': 'Hi Alice'}, uid=B)
    assert r.status_code == 200
    _, msgs = _dm_messages(env)
    assert msgs == [(A, 'Hi Bob'), (B, 'Hi Alice')]


def test_gps_icebreaker_stranger_404(env):
    mid = _gps_match(env)
    r = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                               'text': 'hi'}, uid=STRANGER)
    assert r.status_code == 404
    assert _dm_messages(env) == (None, [])


def test_gps_icebreaker_needs_conversations_flag(env):
    env.flags['conversations'] = False
    mid = _gps_match(env)
    r = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                               'text': 'hi'})
    assert r.status_code == 503


def test_gps_decline_sends_nothing(env):
    mid = _gps_match(env)
    r = _post(env, 'decline', {'match_id': mid, 'kind': 'proximity',
                               'reason': 'Not feeling it'})
    assert r.status_code == 200
    assert r.get_json()['data']['status'] == 'declined'
    assert _dm_messages(env) == (None, [])


def test_unknown_kind_400(env):
    mid = _gps_match(env)
    r = _post(env, 'draft', {'match_id': mid, 'kind': 'carrier-pigeon'})
    assert r.status_code == 400


def test_kind_defaults_to_ble(env):
    # Older clients send no kind: a GPS match id must not resolve as BLE.
    mid = _gps_match(env)
    r = _post(env, 'draft', {'match_id': mid})
    assert r.status_code == 404


def test_ble_icebreaker_also_lands_in_dm(env):
    from integrations.social.models import Encounter
    db = env.db()
    enc = Encounter(user_a_id=A, user_b_id=B, context_type='ble',
                    context_id='ctx-ble-1')
    db.add(enc)
    db.commit()
    mid = enc.id
    db.close()
    r = _post(env, 'approve', {'match_id': mid, 'text': 'Hello from BLE'})
    assert r.status_code == 200, r.get_json()
    conv_id, msgs = _dm_messages(env)
    assert r.get_json()['data']['conversation_id'] == conv_id
    assert msgs == [(A, 'Hello from BLE')]


# ── Review of #147 ─────────────────────────────────────────────────────

def _ble_match(env):
    from integrations.social.models import Encounter
    db = env.db()
    enc = Encounter(user_a_id=A, user_b_id=B, context_type='ble',
                    context_id='ctx-ble-2')
    db.add(enc)
    db.commit()
    mid = enc.id
    db.close()
    return mid


def _say(env, uid, text, source=None):
    """A message in the A-B DM, posted the way the chat screen posts it."""
    from integrations.social.conversation_service import ConversationService
    db = env.db()
    try:
        conv = ConversationService.create(db, kind='dm', member_ids=[A, B],
                                          created_by=uid)
        ConversationService.send_message(
            db, conv['id'], uid, text,
            metadata={'source': source} if source else None)
    finally:
        db.close()


def test_an_earlier_chat_message_does_not_block_the_icebreaker(env):
    # Only an earlier OPENER counts as "already sent", not small talk.
    mid = _gps_match(env)
    _say(env, A, 'hey, we met at the cafe')
    r = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                               'text': 'Breaking the ice properly'})
    assert r.status_code == 200, r.get_json()
    _, msgs = _dm_messages(env)
    assert msgs == [(A, 'hey, we met at the cafe'),
                    (A, 'Breaking the ice properly')]


def test_an_expired_gps_match_takes_no_opener(env):
    from integrations.social.models import ProximityMatch
    mid = _gps_match(env)
    db = env.db()
    db.query(ProximityMatch).filter_by(id=mid).one().expires_at = (
        datetime.utcnow() - timedelta(minutes=1))
    db.commit()
    db.close()
    for path, body in (('draft', {}), ('approve', {'text': 'hi'})):
        r = _post(env, path, dict(body, match_id=mid, kind='proximity'))
        assert r.status_code == 404, (path, r.get_json())
    assert _dm_messages(env) == (None, [])


def test_a_failing_sent_check_sends_nothing(env, monkeypatch):
    # The old lookup answered "not sent" on any error, so a broken DB
    # read could post the opener a second time.
    from integrations.social.conversation_service import ConversationService
    mid = _gps_match(env)
    _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                           'text': 'first'})
    # The recorded 'sent' state answers a second Send by itself; drop it,
    # as when its write was lost, so the DM lookup is what decides.
    from integrations.social.models import Encounter
    db = env.db()
    db.query(Encounter).filter_by(context_type='proximity', context_id=mid) \
        .one().payload = {}
    db.commit()
    db.close()

    def broken(*a, **k):
        raise RuntimeError('db read failed')
    monkeypatch.setattr(ConversationService, 'has_message_from', broken)
    with pytest.raises(RuntimeError):
        _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                               'text': 'second'})
    _, msgs = _dm_messages(env)
    assert msgs == [(A, 'first')]


def test_two_quick_taps_send_one_opener(env, monkeypatch):
    # The second tap arrives while the first is still sending.  Nothing in
    # the process is shared between the two (as between two of central's
    # workers): the first's claim on the match row refuses the second.
    import threading
    from integrations.social import icebreaker_service
    mid = _gps_match(env)
    real_send = icebreaker_service._send_icebreaker_as_dm
    second = {}

    def tap_again():
        second['r'] = _post(env, 'approve', {'match_id': mid,
                                             'kind': 'proximity',
                                             'text': 'Hi (tap 2)'})

    def slow_send(*a, **k):
        if 'thread' not in second:
            second['thread'] = threading.Thread(target=tap_again)
            second['thread'].start()
            second['thread'].join(10)
        return real_send(*a, **k)
    monkeypatch.setattr(icebreaker_service, '_send_icebreaker_as_dm', slow_send)

    first = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                                   'text': 'Hi (tap 1)'})
    assert first.status_code == 200, first.get_json()
    assert second['r'].status_code == 409, second['r'].get_json()
    assert second['r'].get_json()['error'] == 'icebreaker already being sent'
    _, msgs = _dm_messages(env)
    assert msgs == [(A, 'Hi (tap 1)')]
    assert _gps_encounter_payload(env, mid)['icebreaker_a']['status'] == 'sent'


def test_a_send_that_read_the_match_before_another_workers_claim_posts_nothing(
        env, monkeypatch):
    # Worker 2 reads the match row (not sent), then worker 1 claims and
    # sends the whole opener before worker 2 claims.  Worker 2's claim is
    # conditional on the row it read, so it matches no row: no 2nd opener.
    import threading
    from integrations.social import icebreaker_service
    mid = _gps_match(env)
    real_claim = icebreaker_service._claim_icebreaker_send
    first = {}

    def other_worker_first(db, match, side):
        if 'r' not in first:
            t = threading.Thread(target=lambda: first.update(r=_post(
                env, 'approve', {'match_id': mid, 'kind': 'proximity',
                                 'text': 'Hi (worker 1)'})))
            first['r'] = None
            # Worker 2 has read the row; it reads it again inside the
            # claim, so hold that read to before worker 1's claim.
            from sqlalchemy import String, cast
            from integrations.social.models import Encounter
            seen = g_db().query(Encounter.payload, cast(
                Encounter.latest_at, String)).filter(
                Encounter.id == match.id).one()
            t.start()
            t.join(10)
            monkeypatch.setattr(icebreaker_service, '_claim_read', seen,
                                raising=False)
        return real_claim(db, match, side)

    def g_db():
        from flask import g
        return g.db
    monkeypatch.setattr(icebreaker_service, '_claim_icebreaker_send',
                        other_worker_first)
    # The fresh read inside the claim answers what worker 2 read before.
    from sqlalchemy.orm import Query
    real_one = Query.one

    def stale_one(self):
        held = getattr(icebreaker_service, '_claim_read', None)
        if held is not None:
            monkeypatch.setattr(icebreaker_service, '_claim_read', None)
            return held
        return real_one(self)
    monkeypatch.setattr(Query, 'one', stale_one)

    second = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                                    'text': 'Hi (worker 2)'})
    assert first['r'].status_code == 200, first['r'].get_json()
    assert second.status_code == 409, second.get_json()
    assert second.get_json()['error'] == 'icebreaker already being sent'
    _, msgs = _dm_messages(env)
    assert msgs == [(A, 'Hi (worker 1)')]


def test_a_send_that_fails_frees_its_claim(env, monkeypatch):
    from integrations.social import icebreaker_service
    from integrations.social.conversation_service import ConversationError
    mid = _gps_match(env)
    real_send = icebreaker_service._send_icebreaker_as_dm

    def blocked(*a, **k):
        raise ConversationError('cannot start DM with blocked user')
    monkeypatch.setattr(icebreaker_service, '_send_icebreaker_as_dm', blocked)
    r = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                               'text': 'Hi'})
    assert r.status_code == 400
    assert _gps_encounter_payload(env, mid)['icebreaker_a']['status'] == 'pending'
    monkeypatch.setattr(icebreaker_service, '_send_icebreaker_as_dm', real_send)
    r = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                               'text': 'Hi again'})
    assert r.status_code == 200, r.get_json()


def test_a_claim_whose_sender_died_is_taken_over(env, monkeypatch):
    # A worker that claimed the send and died leaves 'sending'; after
    # ICEBREAKER_SENDING_FOR the next Send takes it over.
    from integrations.social import icebreaker_service
    from integrations.social.models import Encounter
    from sqlalchemy.orm.attributes import flag_modified
    mid = _gps_match(env)
    db = env.db()
    row = db.query(Encounter).filter_by(context_type='proximity',
                                        context_id=mid).one()
    payload = dict(row.payload or icebreaker_service._icebreaker_payload_init())
    since = datetime.utcnow().timestamp()
    payload['icebreaker_a'] = {'status': 'sending', 'sending_since': since}
    row.payload = payload
    flag_modified(row, 'payload')
    db.commit()
    db.close()
    body = {'match_id': mid, 'kind': 'proximity', 'text': 'Hi'}
    assert _post(env, 'approve', body).status_code == 409
    later = datetime.utcnow() + icebreaker_service.ICEBREAKER_SENDING_FOR \
        + timedelta(seconds=5)
    monkeypatch.setattr(icebreaker_service, '_now_dt', lambda: later)
    r = _post(env, 'approve', body)
    assert r.status_code == 200, r.get_json()
    _, msgs = _dm_messages(env)
    assert msgs == [(A, 'Hi')]


def test_ble_opener_already_in_the_dm_is_recorded_not_resent(env):
    # The DM commits before the match's 'sent' state; if that state write
    # was lost, the retry must not post the opener again.
    from integrations.social.models import Encounter
    mid = _ble_match(env)
    _say(env, A, 'Hello from BLE', source='encounter_icebreaker')
    r = _post(env, 'approve', {'match_id': mid, 'text': 'Hello from BLE'})
    assert r.status_code == 409
    _, msgs = _dm_messages(env)
    assert msgs == [(A, 'Hello from BLE')]
    db = env.db()
    payload = db.query(Encounter).filter_by(id=mid).one().payload
    db.close()
    assert payload['icebreaker_a']['status'] == 'sent'  # A is user_a


def test_gps_decline_is_recorded_and_published(env, monkeypatch):
    # Review of #147: a GPS decline was neither recorded nor published,
    # while a BLE decline reaches the agent through encounter.icebreaker.
    seen = _published(monkeypatch)
    mid = _gps_match(env)
    r = _post(env, 'decline', {'match_id': mid, 'kind': 'proximity',
                               'reason': 'Not feeling it'})
    assert r.status_code == 200
    side = _gps_encounter_payload(env, mid)
    states = [side.get('icebreaker_a') or {}, side.get('icebreaker_b') or {}]
    assert any(s.get('status') == 'declined' and s.get('decline_reason') == 'Not feeling it'
               for s in states)
    topics = [t for t, _ in seen if t.startswith('com.hevolve.encounter.icebreaker.')]
    assert sorted(topics) == sorted(f'com.hevolve.encounter.icebreaker.{u}' for u in (A, B))
    assert all(p['match_id'] == mid and p['kind'] == 'proximity'
               and p['status'] == 'declined' for _, p in seen)
    assert _dm_messages(env) == (None, [])


def test_gps_send_is_recorded_and_published(env, monkeypatch):
    seen = _published(monkeypatch)
    mid = _gps_match(env)
    r = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity',
                               'text': 'Hey! Saw you at the cafe.'})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()['data']['match_id'] == mid
    side = _gps_encounter_payload(env, mid)
    assert any((side.get(k) or {}).get('status') == 'sent'
               for k in ('icebreaker_a', 'icebreaker_b'))
    assert seen and all(p['match_id'] == mid and p['kind'] == 'proximity'
                        and p['status'] == 'sent' for _, p in seen)


def test_a_declined_gps_match_takes_no_opener(env):
    mid = _gps_match(env)
    _post(env, 'decline', {'match_id': mid, 'kind': 'proximity'})
    r = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity', 'text': 'hi'})
    assert r.status_code == 409
    assert _dm_messages(env) == (None, [])


def test_a_gps_match_without_its_encounter_row_is_not_found(env):
    # reveal_self records the Encounter in a try/except; when that write
    # failed there is no row to keep the icebreaker on.
    mid = _gps_match(env, encounter=False)
    for path, body in (('draft', {}), ('approve', {'text': 'hi'}), ('decline', {})):
        r = _post(env, path, dict(body, match_id=mid, kind='proximity'))
        assert r.status_code == 404, path


def _while_sending(monkeypatch, action):
    """Run ``action`` from another request while the first opener is being
    posted (after its claim, before it is recorded as sent)."""
    import threading
    from integrations.social import icebreaker_service
    real_send, out = icebreaker_service._send_icebreaker_as_dm, {}

    def slow_send(*a, **k):
        t = threading.Thread(target=lambda: out.update(r=action()))
        t.start()
        t.join(10)
        return real_send(*a, **k)
    monkeypatch.setattr(icebreaker_service, '_send_icebreaker_as_dm', slow_send)
    return out


def test_the_other_persons_decline_during_a_send_is_kept(env, monkeypatch):
    # Review of #147, 22 Dec: the send wrote back the whole payload it had
    # read before, so a decline made meanwhile was lost.
    mid = _gps_match(env)
    during = _while_sending(monkeypatch, lambda: _post(
        env, 'decline', {'match_id': mid, 'kind': 'proximity',
                         'reason': 'Not feeling it'}, uid=B))
    r = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity', 'text': 'Hi Bob'})
    assert during['r'].status_code == 200, during['r'].get_json()
    assert r.status_code == 200, r.get_json()
    payload = _gps_encounter_payload(env, mid)
    assert payload['icebreaker_a']['status'] == 'sent'
    assert payload['icebreaker_b']['status'] == 'declined'
    assert payload['icebreaker_b']['decline_reason'] == 'Not feeling it'


def test_a_decline_of_an_opener_on_its_way_is_refused(env, monkeypatch):
    # It used to answer "declined" and then be written over by "sent".
    mid = _gps_match(env)
    during = _while_sending(monkeypatch, lambda: _post(
        env, 'decline', {'match_id': mid, 'kind': 'proximity'}))
    r = _post(env, 'approve', {'match_id': mid, 'kind': 'proximity', 'text': 'Hi Bob'})
    assert r.status_code == 200, r.get_json()
    assert during['r'].status_code == 409, during['r'].get_json()
    assert _gps_encounter_payload(env, mid)['icebreaker_a']['status'] == 'sent'


def test_the_service_sends_and_refuses_outside_a_web_request(env):
    # Review of #147, 23 Dec: the sending rules read flask's g, so only a
    # route could use them.  Here there is no request at all.
    from flask import has_request_context
    from integrations.social.icebreaker_service import (
        IcebreakerMatchNotFound, IcebreakerNeedsDM, IcebreakerRefused,
        approve_icebreaker, decline_icebreaker,
    )
    assert not has_request_context()
    mid = _gps_match(env)
    db = env.db()
    try:
        with pytest.raises(IcebreakerMatchNotFound):
            approve_icebreaker(db, mid, STRANGER, 'Hi', kind='proximity',
                               dms_on=True)
        with pytest.raises(IcebreakerNeedsDM):
            approve_icebreaker(db, mid, A, 'Hi', kind='proximity',
                               dms_on=False)
        _, side, conv_id = approve_icebreaker(
            db, mid, A, 'Hi', kind='proximity', dms_on=True)
        assert side == 'a'
        with pytest.raises(IcebreakerRefused):
            approve_icebreaker(db, mid, A, 'Hi again', kind='proximity',
                               dms_on=True)
        _, side = decline_icebreaker(db, mid, B, 'busy', kind='proximity')
        assert side == 'b'
    finally:
        db.close()
    assert _dm_messages(env) == (conv_id, [(A, 'Hi')])
