"""The server asks the person through Liquid UI, as a tool.

Owner, 2026-10-27: "liquid ui is asked as a tool by server", "the mechanism
shd be same agnostic of hartos consumer, liqiuid ui shd also fanout", "same
for consents via firebase shd fanout in desktop, android, wamp etc".
Design: docs/design/PERSON_ASK_LIQUID_UI_TOOL.md.

One ask is one Liquid UI card, then one Notification row created by
NotificationService.create with a push (the Firebase leg of
realtime.on_notification), all under one id.  The card goes first: its gates
(the kill switch, a halted hive, unsafe content, the allowlist) decide
whether anything reaches the person at all.  The person answers on any
surface; the first answer wins; the asking agent gets it; ``ask.answered``
tells every surface to drop the card.  Reading the ask in the bell is not an
answer.

Real NotificationService, realtime fan-out and in-memory social DB, and for
the card a real LiquidUIService (no server) where the test is about the card.
The boundaries are recorded: core.fcm_sync.send_fcm_push (Google / central's
relay), realtime.publish_event (WAMP) and, in the ``legs`` tests,
liquid_ui_service.push_agent_ui.  No grep tests.

    python -m pytest tests/unit/test_person_ask.py -q
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
from unittest.mock import MagicMock, patch

os.environ['HEVOLVE_DB_PATH'] = ':memory:'

import pytest  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from integrations.social.models import (  # noqa: E402
    Base, Notification, User, db_session, get_engine)

CLIPS = {'type': 'file_request', 'title': 'Send me the clips for your reel',
         'purpose': 'reel_source', 'accept': 'video', 'max_files': 5,
         'prompt_id': '342'}
POST = {'type': 'approval', 'action': 'post_the_reel',
        'description': 'Post today\'s reel?'}


def _rmtree(root):
    """The test venv's shutil.rmtree breaks (os._walk_symlinks_as_files),
    so the temp dirs are removed by hand."""
    for top, dirs, files in os.walk(root, topdown=False):
        for f in files:
            os.remove(os.path.join(top, f))
        for d in dirs:
            os.rmdir(os.path.join(top, d))
    os.rmdir(root)


def _settle():
    for t in [t for t in threading.enumerate() if t.name == 'notify-push']:
        t.join(timeout=5)


def _people():
    Base.metadata.create_all(get_engine())
    for uid in ('10202', '777'):
        with db_session() as db:
            if not db.query(User).filter_by(id=uid).first():
                db.add(User(id=uid, username=f'p{uid}', display_name=f'P {uid}',
                            user_type='human', api_token=f'tok-{uid}'))


@pytest.fixture(autouse=True)
def _no_open_asks():
    """Each test starts with no ask open (the cap counts open asks)."""
    from integrations.agent_engine import person_ask
    with person_ask._lock:
        person_ask._asks.clear()
    yield
    with person_ask._lock:
        person_ask._asks.clear()


@pytest.fixture
def waited_on(monkeypatch):
    """Something waits on every open ask (person_ask.is_held), as a waiting
    tool call or step does: only such asks fill the open-ask limit
    (design_1125 A, v4 M1).  What holds an ask is pinned in
    test_a_question_is_part_of_the_chat."""
    from integrations.agent_engine import person_ask
    monkeypatch.setattr(person_ask, 'is_held', lambda ask_id: True)


def _record(monkeypatch, got):
    monkeypatch.setenv('HEVOLVE_START_BACKGROUND_SERVICES', '1')
    import core.fcm_sync as fcm
    import integrations.social.realtime as rt

    def fake_send(user_id, title, body, data=None, **_k):
        got['pushes'].append((str(user_id), title, body, dict(data or {})))
        return True

    monkeypatch.setattr(fcm, 'send_fcm_push', fake_send)
    monkeypatch.setattr(rt, 'publish_event',
                        lambda topic, data, user_id=None: got['events'].append(
                            (topic, dict(data), user_id)))
    pushed = getattr(rt, '_PUSHED', None)
    if pushed is not None:
        pushed.clear()


@pytest.fixture
def legs(monkeypatch):
    """What left the node for the person: Firebase pushes, WAMP events,
    Liquid UI cards (push_agent_ui recorded) and a saved question's chat.new
    (chat_messages.publish_new recorded: in a session that imported the real
    app, the bus's Crossbar leg posts to WAMP_URL, else localhost:8088, the
    LIVE router on a desktop running Nunba)."""
    _people()
    got = {'pushes': [], 'events': [], 'cards': [], 'chat_new': []}
    _record(monkeypatch, got)
    from integrations.social import chat_messages
    monkeypatch.setattr(chat_messages, 'publish_new', lambda row: got['chat_new'].append(row))
    # Nor its audit line: the audit trail's worker thread reads the users
    # table on the in-memory test DB's one shared connection (StaticPool),
    # and its session's close rolls back what another thread has in flight
    # (the test DB's hazard: a file or MySQL DB gives each session its own).
    import security.audit_trail as audit_trail
    monkeypatch.setattr(audit_trail, 'record_conversation_row', lambda row: None)
    import integrations.agent_engine.liquid_ui_service as lui
    monkeypatch.setattr(lui, 'push_agent_ui',
                        lambda agent_id, card, user_id=None: got['cards'].append(
                            (agent_id, dict(card), user_id)) or True)
    monkeypatch.setattr(lui, 'withdraw_agent_ui', lambda msg_id: 0, raising=False)
    yield got
    _settle()


def _bare_shell():
    """A LiquidUIService with only the state the A2UI push touches (the
    pattern of tests/probes/test_os_pillars._bare_liquid_ui): the REAL
    allowlist, kill switch, hive halt, rate cap and XSS gate."""
    from integrations.agent_engine.liquid_ui_service import LiquidUIService
    svc = LiquidUIService.__new__(LiquidUIService)
    svc.a2ui_enabled = True
    svc._agent_components = {}
    svc._lock = threading.Lock()
    svc._ui_event_cv = threading.Condition()
    svc._a2ui_buckets = {}
    svc._custom_component_types = {}
    svc._data_dir = tempfile.mkdtemp(prefix='person_ask_ui_')
    return svc


@pytest.fixture
def shell(monkeypatch):
    """The real card path: push_agent_ui -> a registered LiquidUIService."""
    from core.platform.registry import get_registry, reset_registry
    _people()
    got = {'pushes': [], 'events': []}
    _record(monkeypatch, got)
    reset_registry()
    svc = _bare_shell()
    get_registry().register('LiquidUIService', lambda: svc)
    got['svc'] = svc
    yield got
    _settle()
    reset_registry()
    _rmtree(svc._data_dir)


def _row(ask_id):
    with db_session(commit=False) as db:
        n = db.query(Notification).filter_by(id=ask_id).first()
        return None if n is None else {
            'user_id': n.user_id, 'type': n.type, 'is_read': bool(n.is_read),
            'target_type': n.target_type, 'target_id': n.target_id,
            'message': n.message}


def _rows():
    with db_session(commit=False) as db:
        return db.query(Notification).filter_by(type='agent_ask').count()


def _ask(**kw):
    from integrations.agent_engine import person_ask
    args = {'user_id': '10202', 'agent_id': '342', 'component': dict(CLIPS),
            'prompt_id': '342', 'title': 'Your Reel Studio agent needs your clips',
            'body': 'Pick the clips for your reel.'}
    args.update(kw)
    return person_ask.ask(args.pop('user_id'), args.pop('agent_id'),
                          args.pop('component'), **args)


def _answered_events(legs, ask_id):
    return [d for t, d, _u in legs['events']
            if t == 'chat.social' and d.get('type') == 'ask.answered'
            and d.get('ask_id') == ask_id]


# -- one ask, every leg, one id ------------------------------------------------

def test_an_ask_is_one_card_one_row_and_one_push_under_one_id(legs):
    out = _ask()
    _settle()
    assert out['ok'] is True and out['refused'] is None
    ask_id = out['ask_id']
    row = _row(ask_id)
    assert row == {'user_id': '10202', 'type': 'agent_ask', 'is_read': False,
                   'target_type': 'person_ask', 'target_id': '342',
                   'message': 'Your Reel Studio agent needs your clips'}
    assert len(legs['pushes']) == 1
    uid, title, _body, data = legs['pushes'][0]
    assert uid == '10202' and title == 'Your Reel Studio agent needs your clips'
    assert data['type'] == 'ui_ask' and data['request_id'] == ask_id
    # central's relay keeps no request_id of a push that is not a consent
    # (fcm_sync._CENTRAL_OWNED_PUSH_KEYS), so the ask's id travels as its own key
    assert data['ask_id'] == ask_id
    # an anonymous-router topic is never where an answer comes from
    assert 'topic_reply' not in data
    assert data['component_type'] == 'file_request'
    assert len(legs['cards']) == 1
    agent_id, card, card_user = legs['cards'][0]
    assert (agent_id, card_user) == ('342', '10202')
    assert card['ask_id'] == ask_id and card['msg_id'] == ask_id
    assert card['type'] == 'file_request' and card['purpose'] == 'reel_source'
    notes = [d for t, d, _u in legs['events']
             if t == 'chat.social' and d.get('msg_id') == ask_id]
    assert [(n['type'], n['id']) for n in notes] == [('agent_ask', ask_id)]


def test_the_ask_rings_the_phone_once_however_often_it_is_fanned(legs):
    from integrations.social.realtime import on_notification
    out = _ask()
    note = {'type': 'agent_ask', 'msg_id': out['ask_id']}
    on_notification('10202', note, push={'title': 't', 'body': 'b'})
    _settle()
    assert len(legs['pushes']) == 1


def test_the_push_carries_no_secret_from_the_asks_words(legs):
    """The push leaves for Google or central's relay: its words pass the one
    egress scrub (secrets, then PII), not DLP alone, which lets a structured
    key through."""
    key = 'sk-ant-' + 'A1b2C3d4E5' * 5
    _ask(component=dict(POST), title=f'Use {key} to post?', body=f'key {key}')
    _settle()
    assert len(legs['pushes']) == 1
    _uid, title, body, data = legs['pushes'][0]
    assert key not in title and key not in body
    assert key not in json.dumps(data)


def test_the_bell_names_an_ask_in_words():
    from integrations.social.models import Notification
    assert Notification(type='agent_ask').title_for_humans() == \
        'Your agent asks you something'


# -- the card goes first: its gates stop everything -------------------------------

def test_the_card_is_stored_and_sent_under_the_asks_id(shell):
    out = _ask()
    _settle()
    assert out['ok'] is True and out['card'] is True
    stored = shell['svc']._agent_components['342']
    assert [c['msg_id'] for c in stored] == [out['ask_id']]
    assert stored[0]['ask_id'] == out['ask_id']
    owner_cards = [d['component'] for t, d, _u in shell['events']
                   if t == 'chat.social' and d.get('type') == 'agent_ui_update']
    assert [c['msg_id'] for c in owner_cards] == [out['ask_id']]


@pytest.mark.parametrize('stop', ['hive_halted', 'a2ui_off', 'unsafe_title'])
def test_a_card_the_gates_refuse_sends_no_row_and_no_push(shell, stop):
    comp = dict(CLIPS)
    if stop == 'a2ui_off':
        shell['svc'].a2ui_enabled = False
    if stop == 'unsafe_title':
        comp['title'] = '<script>alert(1)</script>'
    halted = stop == 'hive_halted'
    before = _rows()
    with patch('security.hive_guardrails.HiveCircuitBreaker.is_halted',
               return_value=halted):
        out = _ask(component=comp, title='')
    _settle()
    assert out == {'ok': False, 'ask_id': None, 'refused': 'not_shown', 'card': False}
    assert shell['pushes'] == []
    assert _rows() == before
    assert shell['svc']._agent_components.get('342', []) == []


def test_an_answered_card_leaves_the_shells_store(shell):
    from integrations.agent_engine import person_ask
    ask_id = _ask(component=dict(POST), title='Post it?')['ask_id']
    assert shell['svc']._agent_components['342']
    assert person_ask.answer_ask(ask_id, {'decision': 'approve'}, '10202')[1] == 200
    assert shell['svc']._agent_components['342'] == []


def test_a_row_that_cannot_be_written_takes_the_card_back(shell, monkeypatch):
    from integrations.agent_engine import person_ask
    from integrations.social.services import NotificationService

    def locked(*_a, **_k):
        raise RuntimeError('database is locked')

    monkeypatch.setattr(NotificationService, 'create', staticmethod(locked))
    out = _ask()
    assert out == {'ok': False, 'ask_id': None, 'refused': 'not_filed', 'card': False}
    assert person_ask._asks == {}
    assert shell['svc']._agent_components['342'] == []
    # the ask itself never rang the phone; the only push is the silent drop
    # (no title, no body), which takes the card off an app that showed it
    assert [(title, body, data['type']) for _u, title, body, data
            in shell['pushes']] == [('', '', 'ask.answered')]
    # the card already reached her phone's topic and the page: they drop it too
    # (review of a802e22de, probe P3), or her answer to it would get 404
    sent = [d['component']['msg_id'] for t, d, _u in shell['events']
            if t == 'chat.social' and d.get('type') == 'agent_ui_update']
    assert len(sent) == 1
    assert len(_answered_events(shell, sent[0])) == 1


def test_an_agents_registered_component_type_can_be_asked(shell):
    """The card gate is the one allowlist: a type an agent registered at
    runtime is asked like a builtin."""
    svc = shell['svc']
    svc._custom_component_types['clip_picker'] = {
        'props': ['title'], 'attributes': {'title': 'str'}, 'events': []}
    out = _ask(component={'type': 'clip_picker', 'title': 'Pick one'}, title='')
    assert out['ok'] is True, out


# -- the answer ------------------------------------------------------------------

def test_the_person_answers_and_the_waiting_tool_gets_it(legs):
    from integrations.agent_engine import person_ask
    ask_id = _ask(component=dict(POST))['ask_id']
    got = {}
    t = threading.Thread(target=lambda: got.update(a=person_ask.wait_for_answer(ask_id, 5)))
    t.start()
    time.sleep(0.1)
    body, code = person_ask.answer_ask(ask_id, {'decision': 'approve'}, '10202')
    t.join(timeout=5)
    _settle()
    assert code == 200 and body['status'] == 'ok'
    assert got['a'] == {'decision': 'approve'}
    assert person_ask.ask_state(ask_id, '10202') == {
        'status': 'answered', 'answer': {'decision': 'approve'}}
    assert _row(ask_id)['is_read'] is True
    assert len(_answered_events(legs, ask_id)) == 1


def test_reading_the_ask_in_the_bell_is_not_an_answer(legs):
    """Mark all read (or a click on the ask's row) flips the row; the ask
    stays open, nothing tells the surfaces it was answered, and her answer
    still counts."""
    from integrations.agent_engine import person_ask
    from integrations.social.services import NotificationService
    ask_id = _ask(component=dict(POST))['ask_id']
    with db_session() as db:
        NotificationService.mark_all_read(db, '10202')
    assert _answered_events(legs, ask_id) == []
    assert person_ask.ask_state(ask_id, '10202')['status'] == 'open'
    assert person_ask.answer_ask(ask_id, {'decision': 'deny'}, '10202')[1] == 200
    assert len(_answered_events(legs, ask_id)) == 1


def test_only_the_person_asked_may_answer(legs):
    from integrations.agent_engine import person_ask
    ask_id = _ask(component=dict(POST))['ask_id']
    for who in ('777', None, ''):
        body, code = person_ask.answer_ask(ask_id, {'decision': 'approve'}, who)
        assert code == 403, who
    assert person_ask.ask_state(ask_id, '10202')['status'] == 'open'
    assert _row(ask_id)['is_read'] is False
    assert _answered_events(legs, ask_id) == []


def test_the_first_answer_wins(legs):
    from integrations.agent_engine import person_ask
    ask_id = _ask(component=dict(POST))['ask_id']
    assert person_ask.answer_ask(ask_id, {'decision': 'approve'}, '10202')[1] == 200
    body, code = person_ask.answer_ask(ask_id, {'decision': 'deny'}, '10202')
    assert code == 409 and body['reason'] == 'already_answered'
    assert body['answer'] == {'decision': 'approve'}
    assert person_ask.ask_state(ask_id, '10202')['answer'] == {'decision': 'approve'}


def test_an_unknown_ask_is_not_found(legs):
    from integrations.agent_engine import person_ask
    body, code = person_ask.answer_ask('no-such-ask', {'x': 1}, '10202')
    assert code == 404 and body['reason'] == 'not_found'


def test_an_ask_this_node_no_longer_holds_is_expired_and_its_card_dropped(legs):
    """After a restart the waiting tool is gone, but the card is still on her
    devices: her answer is told it came too late, and every surface drops it."""
    from integrations.agent_engine import person_ask
    ask_id = _ask(component=dict(POST))['ask_id']
    with person_ask._lock:
        person_ask._asks.clear()          # what a restart leaves
    body, code = person_ask.answer_ask(ask_id, {'decision': 'approve'}, '777')
    assert code == 404                    # someone else learns nothing
    assert _row(ask_id)['is_read'] is False
    body, code = person_ask.answer_ask(ask_id, {'decision': 'approve'}, '10202')
    assert code == 410 and body['reason'] == 'expired'
    assert _row(ask_id)['is_read'] is True
    assert len(_answered_events(legs, ask_id)) == 1


def test_an_answer_must_be_a_small_shallow_object(legs, monkeypatch):
    from integrations.agent_engine import person_ask
    ask_id = _ask(component=dict(POST))['ask_id']
    deep = {}
    node = deep
    for _ in range(3000):
        node['a'] = {}
        node = node['a']
    for bad in ('yes', ['a'], None, 3, {'note': 'x' * (person_ask.MAX_ANSWER_BYTES + 1)},
                deep, {'a': {'b': {'c': {'d': {'e': {'f': {'g': {'h': {'i': 1}}}}}}}}}):
        body, code = person_ask.answer_ask(ask_id, bad, '10202')
        assert code == 400 and body['reason'] == 'bad_answer', str(bad)[:40]
    assert person_ask.ask_state(ask_id, '10202')['status'] == 'open'


def test_no_answer_in_time_leaves_the_ask_open(legs):
    from integrations.agent_engine import person_ask
    ask_id = _ask(component=dict(POST))['ask_id']
    t0 = time.monotonic()
    assert person_ask.wait_for_answer(ask_id, 0.2) is None
    assert time.monotonic() - t0 < 2
    assert _row(ask_id)['is_read'] is False
    assert person_ask.answer_ask(ask_id, {'decision': 'later'}, '10202')[1] == 200


def test_what_the_agent_reads_back(legs):
    """Open, answered, gone (a restart, or kept past ANSWERED_KEEP_S), and
    nothing at all for an agent of another person."""
    from integrations.agent_engine import person_ask
    ask_id = _ask(component=dict(POST))['ask_id']
    assert person_ask.ask_state(ask_id, '10202') == {'status': 'open', 'answer': None}
    assert person_ask.ask_state(ask_id, '777') == {'status': 'not_found', 'answer': None}
    person_ask.answer_ask(ask_id, {'decision': 'approve'}, '10202')
    assert person_ask.ask_state(ask_id, '777') == {'status': 'not_found', 'answer': None}
    with person_ask._lock:
        person_ask._asks[ask_id].answered_at -= person_ask.ANSWERED_KEEP_S + 1
    _ask(component={'type': 'approval', 'action': 'another'})   # prunes on the way in
    assert person_ask.ask_state(ask_id, '10202') == {'status': 'expired', 'answer': None}


# -- never more than a few at once ---------------------------------------------------

def test_the_same_question_asked_again_is_the_same_ask(legs):
    before = _rows()
    first = _ask(component=dict(POST))
    again = _ask(component=dict(POST))
    _settle()
    assert again['ok'] is True and again['ask_id'] == first['ask_id']
    assert again.get('reused') is True
    assert len(legs['pushes']) == 1 and len(legs['cards']) == 1
    assert _rows() == before + 1


def test_a_person_has_at_most_a_few_open_asks(legs, waited_on):
    from integrations.agent_engine import person_ask
    ids = [_ask(component={'type': 'approval', 'action': f'a{i}'})['ask_id']
           for i in range(person_ask.MAX_OPEN_PER_PERSON)]
    assert all(ids)
    over = _ask(component={'type': 'approval', 'action': 'one_more'})
    _settle()
    assert over == {'ok': False, 'ask_id': None, 'refused': 'too_many_open_asks',
                    'card': False}
    assert len(legs['pushes']) == person_ask.MAX_OPEN_PER_PERSON
    # another person is not held back by hers
    assert _ask(user_id='777', component={'type': 'approval', 'action': 'x'})['ok']
    # answering one makes room
    person_ask.answer_ask(ids[0], {'decision': 'approve'}, '10202')
    assert _ask(component={'type': 'approval', 'action': 'one_more'})['ok'] is True


# -- what is never asked or answered this way ----------------------------------------

@pytest.mark.parametrize('field', [
    {'name': 'password', 'type': 'password', 'secret': True},
    {'name': 'pw', 'type': 'PASSWORD'},
    {'name': 'pw', 'input_type': 'password'},
    {'name': 'pw', 'secret': 'true'},
    {'name': 'password', 'type': 'text', 'label': 'Your Instagram password'},
    {'name': 'api_key', 'type': 'text', 'label': 'Paste your OpenAI key'},
    # a name in any spelling (review of a802e22de, probe S1)
    *({'name': n, 'type': 'text'} for n in (
        'userPassword', 'confirmPassword', 'newPassword', 'instagramPassword',
        'accessToken', 'refreshToken', 'authToken', 'apiToken', 'clientSecret',
        'secretKey', 'privateKey', 'sessionCookie', 'API-Key')),
    # ... where an acronym ends, and with a number on it (review of
    # e6eed01ae, probes P4 and P5)
    *({'name': n, 'type': 'text'} for n in (
        'DBPassword', 'SSHPassword', 'APIToken', 'JWTToken', 'AWSSecretKey',
        'password1', 'password2', 'pwd2')),
    # what a person is only asked through the vault
    *({'name': n, 'type': 'text'} for n in (
        'otp', 'pin', 'cvv', 'card_number', 'passcode', 'seed_phrase', 'upiPin',
        'otp_code', 'OTPCode', 'PINNumber', 'otp1', 'CVV2')),
    # ... and glued into one lowercase word (review of 83f44ebb1, M1)
    *({'name': n, 'type': 'text'} for n in (
        'newpassword', 'confirmpassword', 'userpassword', 'NEWPASSWORD',
        'accesstoken', 'apitoken', 'authtoken', 'refreshtoken', 'clientsecret',
        'secretkey', 'privatekey', 'otpcode', 'cardnumber', 'seedphrase',
        'pinnumber', 'onetimecode')),
])
def test_a_component_that_asks_for_a_secret_is_refused(legs, field):
    form = {'type': 'form', 'title': 'Your login',
            'fields': [{'name': 'user', 'type': 'text'}, field], 'action': '/x'}
    out = _ask(component=form)
    _settle()
    assert out['ok'] is False and out['refused'] == 'secrets_go_to_the_vault'
    assert legs['pushes'] == [] and legs['cards'] == []


@pytest.mark.parametrize('field', [
    {'name': 'pin_code', 'type': 'text', 'label': 'PIN code'},     # a postal code
    {'name': 'max_tokens', 'type': 'number'},
    {'name': 'token_type', 'type': 'text'},
    {'name': 'tokenizer', 'type': 'text'},
    {'name': 'secret_name', 'type': 'text'},
    {'name': 'note', 'type': 'text', 'label': 'Send me a token of appreciation'},
    {'name': 'note', 'type': 'text', 'label': 'Pass the clips to me'},
    {'name': 'note', 'type': 'text', 'label': "What's the secret to your best reel?"},
    # an ask's words are not read for secrets: what a word list refused
    # (review of e6eed01ae, probes P1-P3)
    {'name': 'zip', 'type': 'text', 'label': 'Delivery address PIN code'},
    {'name': 'zip', 'type': 'text', 'placeholder': 'Enter your 6-digit PIN code'},
    {'name': 'note', 'type': 'text', 'label': 'Loved the edit! Pin it to your profile?'},
    {'name': 'doc', 'type': 'text', 'label': 'Upload your boarding pass'},
    {'name': 'doc', 'type': 'text', 'hint': 'Upload the PWD approval letter'},
    {'name': 'note', 'type': 'text', 'label': 'Add chocolate cookie to the cart?'},
    # a short secret word is not read inside a glued name
    {'name': 'boardingpass', 'type': 'text'},
    {'name': 'compass', 'type': 'text'},
    {'name': 'spin', 'type': 'number'},
    # a field not marked secret, however the marker is spelled
    *({'name': 'note', 'type': 'text', 'secret': v} for v in (False, None, 0, '')),
])
def test_everyday_words_are_not_a_secret(legs, field):
    form = {'type': 'form', 'title': 'Tell me',
            'fields': [{'name': 'user', 'type': 'text'}, field], 'action': '/x'}
    out = _ask(component=form)
    assert out['ok'] is True, out


@pytest.mark.parametrize('where', ['component', 'ask'])
def test_an_asks_title_and_body_are_not_read_for_secrets(legs, where):
    words = 'Here is the first pass of your reel. Approve?'
    if where == 'component':
        out = _ask(component=dict(POST, description=words), title='', body='')
    else:
        out = _ask(component=dict(POST), title='The first pass', body=words)
    _settle()
    assert out['ok'] is True, out
    assert len(legs['cards']) == 1 and len(legs['pushes']) == 1


@pytest.mark.parametrize('answer', [
    {'password': 'hunter2-hunter2'},
    {'api_key': 'sk-proj-abcdefghijklmnopqrstuvwxyz0123456789'},
    {'note': 'my key is sk-proj-abcdefghijklmnopqrstuvwxyz0123456789'},
    {'values': {'userPassword': 'hunter2-hunter2'}},
    {'values': {'accessToken': 'opaque-value'}},
    {'values': {'otp': '482913'}},
    # a glued name (review of 83f44ebb1, M1), and a secret under a secret's
    # name one level down
    {'values': {'newpassword': 'hunter2'}},
    {'values': {'userpassword': 'hunter2'}},
    {'values': {'accesstoken': 'opaque-value'}},
    {'values': {'otpcode': '482913'}},
    {'password': {'value': 'hunter2'}},
    {'values': {'password': ['hunter2']}},
])
def test_an_answer_that_carries_a_secret_is_refused(legs, answer):
    from integrations.agent_engine import person_ask
    ask_id = _ask(component={'type': 'form', 'title': 'Tell me',
                             'fields': [{'name': 'note', 'type': 'text'}],
                             'action': '/x'})['ask_id']
    body, code = person_ask.answer_ask(ask_id, answer, '10202')
    assert code == 400 and body['reason'] == 'secrets_go_to_the_vault'
    assert person_ask.ask_state(ask_id, '10202')['status'] == 'open'


@pytest.mark.parametrize('marker', ['on', 'y', 2, [1], {'yes': 1}, 'false'])
def test_a_field_the_page_would_mask_is_refused(legs, marker):
    """The desktop page draws a password box for a field whose ``secret`` is
    truthy the way JavaScript reads it (AgentOverlay.jsx), 'false' and [1]
    included; such a field is never asked here (review of 83f44ebb1, S1)."""
    form = {'type': 'form', 'title': 'Tell me', 'action': '/x',
            'fields': [{'name': 'note', 'type': 'text', 'secret': marker}]}
    out = _ask(component=form)
    assert out['ok'] is False and out['refused'] == 'secrets_go_to_the_vault'


def test_an_answer_with_an_everyday_field_is_taken(legs):
    from integrations.agent_engine import person_ask
    ask_id = _ask(component={'type': 'form', 'title': 'Where to?',
                             'fields': [{'name': 'pin_code', 'type': 'text'}],
                             'action': '/x'})['ask_id']
    body, code = person_ask.answer_ask(ask_id, {'values': {'pin_code': '560001'}}, '10202')
    assert code == 200, body


@pytest.mark.parametrize('empty', ['', '   ', True, None])
def test_an_answer_whose_secret_field_is_empty_is_taken(legs, empty):
    """A secret's name with nothing under it carries no secret: only a value
    under it is refused."""
    from integrations.agent_engine import person_ask
    ask_id = _ask(component={'type': 'form', 'title': 'Tell me',
                             'fields': [{'name': 'note', 'type': 'text'}],
                             'action': '/x'})['ask_id']
    answer = {'values': {'note': 'hi', 'password': empty}}
    body, code = person_ask.answer_ask(ask_id, answer, '10202')
    assert code == 200, body


def test_an_ask_with_no_person_is_refused(legs):
    out = _ask(user_id='')
    assert out['ok'] is False and out['refused'] == 'no_person'


def test_an_ask_that_is_not_a_component_is_refused(legs):
    out = _ask(component='post it?')
    assert out['ok'] is False and out['refused'] == 'not_an_object'
    assert legs['cards'] == []


# -- file_request: the picks are the agent's files ------------------------------------

def test_file_request_is_a_liquid_ui_component_with_a_typed_contract():
    from integrations.agent_engine.liquid_ui_service import (
        COMPONENT_TYPES, validate_component)
    assert 'file_request' in COMPONENT_TYPES
    entry = COMPONENT_TYPES['file_request']
    errors = [i for i in validate_component('file_request', dict(CLIPS), entry)
              if i['level'] == 'error']
    assert errors == []
    missing = [i for i in validate_component(
        'file_request', {'type': 'file_request', 'title': 'x'}, entry)
        if i['level'] == 'error']
    assert [i['path'] for i in missing] == ['purpose']


@pytest.mark.parametrize('comp, prompt, reason', [
    (dict(CLIPS, purpose='song'), '342', 'unknown_purpose'),
    (dict(CLIPS, purpose='reel'), '342', 'unknown_purpose'),
    (dict(CLIPS), None, 'no_agent'),
])
def test_a_file_request_the_store_could_not_take_is_refused(legs, comp, prompt, reason):
    if prompt is None:
        comp.pop('prompt_id')
    out = _ask(component=comp, prompt_id=prompt)
    assert out['ok'] is False and out['refused'] == reason
    assert legs['cards'] == [] and legs['pushes'] == []


def test_a_logo_is_asked_for_one_file(legs):
    _ask(component=dict(CLIPS, purpose='logo', accept='image', max_files=4))
    assert legs['cards'][-1][1]['max_files'] == 1


@pytest.mark.parametrize('purpose, accept', [
    ('reel_source', 'video'), ('logo', 'image'), ('song_audio', 'audio'),
    ('chat_attachment', None)])
def test_a_file_request_names_the_kind_of_file_its_store_takes(legs, purpose, accept):
    """An agent that names no ``accept`` gets the kind its store takes for the
    purpose, so a surface opens the right picker (review of RN 8bf1da4a5: a
    logo ask opened the video picker); several kinds name none."""
    comp = {k: v for k, v in CLIPS.items() if k != 'accept'}
    out = _ask(component=dict(comp, purpose=purpose))
    assert out['ok'], out
    assert legs['cards'][-1][1].get('accept') == accept


@pytest.mark.parametrize('purpose, written, shown', [
    ('logo', 'video', 'image'), ('reel_source', 'image', 'video'),
    ('song_audio', 'video/mp4', 'audio'),
    ('chat_attachment', 'image', 'image'), ('chat_attachment', 'font', None)])
def test_an_agents_accept_never_contradicts_its_store(legs, purpose, written, shown):
    """An agent's ``accept`` that names a kind the store refuses for the
    purpose opened a picker whose every pick the store then turned away
    (review of ec468c821): the kind shown is the store's."""
    out = _ask(component=dict(CLIPS, purpose=purpose, accept=written))
    assert out['ok'], out
    assert legs['cards'][-1][1].get('accept') == shown


@pytest.fixture
def store(monkeypatch):
    """A real user file store in a temp dir (no disk margin: the test files
    are bytes), behind the one binding rule (core.chat_attachments)."""
    import core.chat_attachments as ca
    from core.user_file_store import UserFileStore
    root = tempfile.mkdtemp(prefix='person_ask_store_')
    st = UserFileStore(root, policy={'free_margin': 0})
    monkeypatch.setattr(ca, 'get_user_file_store', lambda: st)
    yield st
    _rmtree(root)


def _sent(st, user, data, purpose='reel_source', name='look.mp4'):
    out = st.put_file(user, data, name=name, mime='video/mp4', purpose=purpose)
    assert out.get('xid'), out
    return out['xid']


def test_her_picks_are_bound_to_the_agent_that_asked(legs, store):
    from core.chat_attachments import latest_inbound
    from integrations.agent_engine import person_ask
    ask_id = _ask()['ask_id']
    xids = [_sent(store, '10202', b'clip one'), _sent(store, '10202', b'clip two')]
    body, code = person_ask.answer_ask(ask_id, {'xids': xids}, '10202')
    assert code == 200, body
    bound = latest_inbound('10202', '342', request_id=ask_id)
    assert [f['xid'] for f in bound] == xids
    assert person_ask.ask_state(ask_id, '10202')['answer'] == {'xids': xids}


@pytest.mark.parametrize('case', ['not_held', 'another_persons', 'wrong_purpose',
                                  'too_many', 'extra_key', 'not_an_xid', 'none'])
def test_picks_the_store_does_not_hold_for_her_are_refused(legs, store, case):
    from integrations.agent_engine import person_ask
    ask_id = _ask(component=dict(CLIPS, max_files=2))['ask_id']
    mine = _sent(store, '10202', b'clip one')
    answer = {
        'not_held': {'xids': [mine, 'ab' * 32]},
        'another_persons': {'xids': [_sent(store, '777', b'his clip')]},
        'wrong_purpose': {'xids': [_sent(store, '10202', b'a doc', 'chat_attachment')]},
        'too_many': {'xids': [mine, _sent(store, '10202', b'2'),
                              _sent(store, '10202', b'3')]},
        'extra_key': {'xids': [mine], 'note': 'hi'},
        'not_an_xid': {'xids': ['not-an-xid']},
        'none': {'xids': []},
    }[case]
    body, code = person_ask.answer_ask(ask_id, answer, '10202')
    assert code == 400, body
    assert body['reason'] in ('files_not_received', 'bad_answer')
    assert person_ask.ask_state(ask_id, '10202')['status'] == 'open'


def test_a_file_ask_names_its_purpose_to_the_door_that_takes_the_files(legs):
    """Nunba's /api/chat-sync/files/push takes a file for an ask only while
    that ask is open, for that person, and for the purpose the ask names."""
    from integrations.agent_engine import person_ask
    ask_id = _ask()['ask_id']
    assert person_ask.open_file_request(ask_id, '10202') == {
        'purpose': 'reel_source', 'prompt_id': '342', 'max_files': 5}
    assert person_ask.open_file_request(ask_id, '777') is None
    assert person_ask.open_file_request('nope', '10202') is None
    other = _ask(component=dict(POST))['ask_id']
    assert person_ask.open_file_request(other, '10202') is None
    person_ask.answer_ask(other, {'decision': 'approve'}, '10202')
    with person_ask._lock:
        person_ask._asks[ask_id].answered_at = time.time()
    assert person_ask.open_file_request(ask_id, '10202') is None


# -- the tool every agent has -----------------------------------------------------

def _tool(user='10202'):
    """The tool as the model reads it: a refused ask raises
    core.tool_refusal.ToolRefused with its reply word for word (design d2)."""
    from integrations.agent_engine import person_ask
    from tests.unit.tool_reply import reply_of
    name, desc, func = person_ask.ask_person_tool(user, '342')
    assert name == 'ask_person' and 'any of their devices' in desc
    return lambda *a, **k: reply_of(func, *a, **k)


def test_every_agent_has_the_tool_on_its_main_leg():
    from core.agent_tool_menu import main_leg_core_tools
    from core.agent_tools import build_core_tool_closures
    ctx = {'user_id': '10202', 'prompt_id': '342', 'agent_data': {},
           'helper_fun': MagicMock(), 'user_prompt': '10202_342',
           'request_id_list': {}, 'recent_file_id': None, 'scheduler': None,
           'send_message_to_user1': lambda *a, **k: None,
           'retrieve_json': json.loads, 'strip_json_values': lambda d: d,
           'save_conversation_db': lambda *a, **k: None}
    tools = build_core_tool_closures(ctx)
    assert 'ask_person' in [t[0] for t in main_leg_core_tools(tools)]


def test_the_tool_returns_the_answer_when_it_comes_in_time(legs):
    from integrations.agent_engine import person_ask
    func = _tool()

    def answer_soon():
        for _ in range(50):
            if legs['cards']:
                person_ask.answer_ask(legs['cards'][-1][1]['ask_id'],
                                      {'decision': 'approve'}, '10202')
                return
            time.sleep(0.05)

    answering = threading.Thread(target=answer_soon)
    answering.start()
    reply = json.loads(func(json.dumps(POST), 5))
    # the answer goes on to drop the card everywhere, the phone's push
    # included; let it finish so teardown's _settle sees a started push
    answering.join(timeout=5)
    assert reply['answered'] is True and reply['answer'] == {'decision': 'approve'}


def test_the_tool_holds_the_ask_when_the_person_has_not_answered(legs):
    from integrations.agent_engine import person_ask
    func = _tool()
    reply = json.loads(func(json.dumps(POST), 0))
    assert reply['answered'] is False and reply['status'] == 'waiting_for_person'
    # The held reply names the tool to read the answer with by its
    # registered name, as a whole word (it was hand-written).
    name = person_ask.ask_person_tool('10202', '342')[0]
    assert re.search(r'\b%s\(ask_id=' % re.escape(name), reply['note']), reply['note']
    ask_id = reply['ask_id']
    assert person_ask.answer_ask(ask_id, {'decision': 'approve'}, '10202')[1] == 200
    later = json.loads(func('', 0, ask_id))
    assert later['answered'] is True and later['answer'] == {'decision': 'approve'}


def test_the_tool_says_when_an_ask_is_gone(legs):
    from integrations.agent_engine import person_ask
    func = _tool()
    ask_id = json.loads(func(json.dumps(POST), 0))['ask_id']
    with person_ask._lock:
        person_ask._asks.clear()          # a restart
    reply = json.loads(func('', 0, ask_id))
    assert reply['answered'] is False and reply['status'] == 'expired'
    # another person's agent learns nothing of hers
    ask_id = json.loads(func(json.dumps(POST), 0))['ask_id']
    person_ask.answer_ask(ask_id, {'decision': 'approve'}, '10202')
    theirs = json.loads(_tool('777')('', 0, ask_id))
    assert theirs['answered'] is False and theirs['status'] == 'not_found'
    assert 'answer' not in theirs or theirs['answer'] is None


def test_the_tool_reports_a_refusal_instead_of_asking(legs):
    func = _tool()
    reply = json.loads(func('not json', 0))
    assert reply['answered'] is False and reply['refused'] == 'not_an_object'
    assert legs['cards'] == []


def test_the_tool_names_the_purposes_a_file_request_takes():
    """Live, 2026-11-01 (agent 342, request 5da92036): seven file_requests
    under five purposes the model made up ('reel_clips' twice), all refused.
    The store takes 'reel_source'; the tool's component example showed it,
    but nothing listed the purposes there are."""
    from core.user_file_store import INBOUND_PURPOSES
    from integrations.agent_engine import person_ask
    _name, desc, _func = person_ask.ask_person_tool('10202', '342')
    assert [p for p in INBOUND_PURPOSES if p not in desc] == []


def test_a_wrong_purpose_is_told_the_purposes_there_are(legs):
    """The refusal of a purpose the store does not keep names the ones it
    does, so the agent's next ask can name one; nothing is guessed for it."""
    from core.user_file_store import INBOUND_PURPOSES
    func = _tool()
    wrong = {'type': 'file_request', 'purpose': 'reel_clips', 'accept': 'video'}
    reply = json.loads(func(json.dumps(wrong), 0))
    assert reply['refused'] == 'unknown_purpose'
    assert reply['purposes'] == list(INBOUND_PURPOSES)
    assert legs['cards'] == []
    # Its reason too: an ask with none is not sent (test_an_ask_says_who_and_why).
    again = json.loads(func(json.dumps(dict(wrong, purpose='reel_source',
                                            description='Send the clips for your reel.')), 0))
    assert again['status'] == 'waiting_for_person', again
    assert legs['cards'][-1][1]['purpose'] == 'reel_source'


def test_the_main_leg_menu_offers_the_tool_under_the_name_it_registers():
    """The menu that decides what a turn's agent sees and the tool's own
    registration read one name (core.agent_tool_menu.ASK_PERSON_TOOL)."""
    from core.agent_tool_menu import MAIN_LEG_CORE_TOOLS
    from integrations.agent_engine import person_ask
    assert person_ask.ask_person_tool('10202', '342')[0] in MAIN_LEG_CORE_TOOLS


def test_other_refusals_name_no_purposes(legs):
    reply = json.loads(_tool()('not json', 0))
    assert 'purposes' not in reply


# -- every refusal says what was wrong and what to do (owner 11-09) ------------------

def _refused_reply(func, component):
    """The tool's refused reply: the failed shape it always had, plus a note."""
    from tests.unit.tool_reply import reply_of
    sent = component if isinstance(component, str) else json.dumps(component)
    reply = json.loads(reply_of(func, sent, 0))
    assert reply['answered'] is False and reply['status'] == 'refused', reply
    assert reply['note'].startswith('Not sent'), reply
    return reply


def test_too_many_open_asks_names_the_agents_own_questions_to_read(legs, waited_on):
    """Owner 11-09: "all refusals shd hint llm on what was wrong with tool
    call".  66 of the desktop's 135 failing tool replies were this refusal
    as a bare code, and the 4B asked again (hartos-16, llm_outbound.jsonl).
    The note says how many are open, not to ask again, and which of this
    agent's own asks to read; another agent is never shown them."""
    from integrations.agent_engine import person_ask
    func = _tool()
    ids = [json.loads(func(json.dumps(dict(POST, action=f'a{i}')), 0))['ask_id']
           for i in range(person_ask.MAX_OPEN_PER_PERSON)]
    reply = _refused_reply(func, dict(POST, action='one_more'))
    assert reply['refused'] == 'too_many_open_asks'
    note = reply['note']
    assert f'{person_ask.MAX_OPEN_PER_PERSON} questions' in note, note
    assert 'Do not ask again' in note and all(i in note for i in ids), note
    assert re.search(r'\bask_person\(ask_id=', note), note
    theirs = _refused_reply(person_ask.ask_person_tool('10202', '999')[2],
                            dict(POST, action='theirs'))
    assert theirs['refused'] == 'too_many_open_asks'
    assert not any(i in theirs['note'] for i in ids), theirs['note']
    assert "other agents' questions" in theirs['note'], theirs['note']
    person_ask.answer_ask(ids[0], {'decision': 'approve'}, '10202')
    again = json.loads(func(json.dumps(dict(POST, action='one_more')), 0))
    assert again['status'] == 'waiting_for_person', again


@pytest.mark.parametrize('sent, says', [
    ('not json', 'not JSON'),
    ('[1, 2]', 'not an object'),
    ('{"description": "Why I ask."}', 'no "type"'),
])
def test_a_component_that_is_not_an_ask_is_told_its_shape(legs, sent, says):
    reply = _refused_reply(_tool(), sent)
    assert reply['refused'] == 'not_an_object'
    assert says in reply['note'] and '"type": "form"' in reply['note'], reply['note']
    assert legs['cards'] == []


SECRET = {'type': 'form', 'description': 'To sign you in.',
          'fields': [{'name': 'password', 'type': 'password'}]}
FILES = {'type': 'file_request', 'purpose': 'reel_source',
         'description': 'Send the clips for your reel.'}


@pytest.mark.parametrize('case, code, says', [
    ('no_person', 'no_person', 'no person to ask'),
    # request_resource is not on the main leg (MAIN_LEG_CORE_TOOLS), so the
    # note also names request_tools, which attaches it by name (review of
    # dead56131: a model told only "request_resource" got "tool not found").
    ('secret', 'secrets_go_to_the_vault', 'request_tools with need="request_resource"'),
    ('purpose', 'unknown_purpose', 'one of purposes'),
    ('no_reason', 'say_why_in_description', '"description"'),
    ('no_agent', 'no_agent', 'without the files'),
    ('not_shown', 'not_shown', 'carry on without asking'),
    ('not_filed', 'not_filed', 'Try once more later'),
])
def test_every_refusal_says_what_was_wrong_and_what_to_do(legs, monkeypatch, case, code, says):
    from integrations.agent_engine import person_ask
    import integrations.agent_engine.liquid_ui_service as lui
    from integrations.social.services import NotificationService
    func, comp = _tool(), dict(POST)
    if case == 'no_person':
        monkeypatch.setattr(person_ask, 'person_to_ask', lambda *a, **k: '')
    elif case == 'secret':
        comp = dict(SECRET)
    elif case == 'purpose':
        comp = dict(FILES, purpose='reel_clips')
    elif case == 'no_reason':
        comp = {'type': 'approval', 'action': 'post_the_reel'}
    elif case == 'no_agent':
        func, comp = person_ask.ask_person_tool('10202', None)[2], dict(FILES)
    elif case == 'not_shown':
        monkeypatch.setattr(lui, 'push_agent_ui', lambda *a, **k: False)
    elif case == 'not_filed':
        def _no_row(*a, **k):
            raise RuntimeError('the row could not be written')
        monkeypatch.setattr(NotificationService, 'create', _no_row)
    reply = _refused_reply(func, comp)
    assert reply['refused'] == code, reply
    assert says in reply['note'], reply['note']


def test_an_ask_id_she_has_no_question_under_says_which_id_to_use(legs):
    """5 of the 6 ask_id reads measured were made-up ids (review of
    dead56131): the note says how to ask instead."""
    reply = json.loads(_tool()('', 0, 'no-such-ask'))
    assert reply['answered'] is False and reply['status'] == 'not_found', reply
    assert 'leave ask_id empty' in reply['note'], reply


def test_the_secret_note_names_tools_the_agent_can_reach():
    """The note's route works from the main leg: request_tools is registered
    on both legs (register_request_tools) and attaches a core closure the
    need names; request_resource is one (build_core_tool_closures)."""
    from core.agent_tool_menu import MAIN_LEG_CORE_TOOLS
    from integrations.agent_engine import person_ask
    note = person_ask._refusal_note('secrets_go_to_the_vault', {}, '10202', '342', False)
    assert 'request_resource' not in MAIN_LEG_CORE_TOOLS
    assert 'request_tools with need="request_resource"' in note, note


def test_too_many_open_asks_lists_only_this_persons_questions(legs, waited_on):
    """Review of dead56131 (mutant M7 survived): the same agent asking two
    people; the one refused is shown only the questions open with them."""
    from integrations.agent_engine import person_ask
    hers, his = _tool('10202'), _tool('777')
    her_ids = [json.loads(hers(json.dumps(dict(POST, action=f'h{i}')), 0))['ask_id']
               for i in range(person_ask.MAX_OPEN_PER_PERSON)]
    his_ids = [json.loads(his(json.dumps(dict(POST, action=f'm{i}')), 0))['ask_id']
               for i in range(person_ask.MAX_OPEN_PER_PERSON)]
    note = _refused_reply(his, dict(POST, action='one_more'))['note']
    assert all(i in note for i in his_ids), note
    assert not any(i in note for i in her_ids), note


def test_an_own_turn_refusal_lists_own_turn_questions(legs, waited_on):
    """The person's own turn counts and lists the asks of the person's own
    turns, never background work's (the open-ask limit is per kind)."""
    from integrations.agent_engine import person_ask
    own = person_ask.ask_person_tool('10202', '342', request_id=lambda: 'req-own-turn')[2]
    ids = [json.loads(own(json.dumps(dict(POST, action=f'o{i}')), 0))['ask_id']
           for i in range(person_ask.MAX_OPEN_PER_PERSON)]
    note = _refused_reply(own, dict(POST, action='one_more'))['note']
    assert 'from background work' not in note, note
    assert all(i in note for i in ids), note


def test_the_tool_never_waits_longer_than_its_ceiling(legs, monkeypatch):
    from integrations.agent_engine import person_ask
    monkeypatch.setattr(person_ask, 'MAX_WAIT_S', 0.2)
    func = _tool()
    t0 = time.monotonic()
    reply = json.loads(func(json.dumps(POST), 3600))
    assert reply['answered'] is False
    assert time.monotonic() - t0 < 2
