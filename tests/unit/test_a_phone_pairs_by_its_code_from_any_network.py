"""A phone that never met this desktop pairs by a code, over the relay.

The phone shows a code; its owner types it on the desktop (POST
/api/social/channels/pair/verify, device: true).  Both ends turn the code and
the account into the same two values: the relay inbox the phone reads, and a
key for a MAC.  The desktop publishes one offer there (its own inbox and
keys), and the phone's HELLO then carries a claim made with the same key.
That claim is the owner's yes, so the phone is admitted with no Allow card.
The router carries all of it and never the code.
"""
import logging
import os
import sys
import threading
import time
import uuid

os.environ['HEVOLVE_DB_PATH'] = ':memory:'

import jwt as pyjwt  # noqa: E402
import pytest  # noqa: E402
from flask import Flask  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from core.peer_link import link as link_mod  # noqa: E402
from core.peer_link import relay as relay_mod  # noqa: E402
from core.peer_link.link_manager import reset_link_manager  # noqa: E402
from core.peer_link.relay import RelayHub, relay_topic  # noqa: E402
from integrations.channels import security as pairing  # noqa: E402
from integrations.social import api_channels  # noqa: E402
from integrations.social.api_channels import channel_user_bp  # noqa: E402
from integrations.social.auth import generate_jwt  # noqa: E402
from integrations.social.consent_service import ConsentService, device_scope  # noqa: E402
from integrations.social.models import Base, User, db_session, get_engine  # noqa: E402
from security.channel_encryption import get_x25519_public_hex  # noqa: E402
from security.node_integrity import canonical_payload, get_public_key_hex  # noqa: E402
from tests.unit.test_device_access_gate import Phone  # noqa: E402
from tests.unit.test_peer_link_device_links import _accept, _hello  # noqa: E402
from tests.unit.test_peer_link_relay import MemoryRouter  # noqa: E402

ACCOUNT = '40021'
CODE = 'ABCD2345'
URL = '/api/social/channels/pair/verify'


def _no_code_open():
    code = getattr(pairing, 'phone_code', None)
    if code is not None:
        code.forget()


@pytest.fixture(autouse=True)
def _desktop(monkeypatch):
    for name in ('TRUSTED_PROXY', 'NUNBA_CI'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', ACCOUNT)
    engine = get_engine()
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with db_session(commit=True) as db:
        db.add(User(id=ACCOUNT, username='owner', user_type='human'))
        db.add(User(id='77', username='someone_else', user_type='human'))
    reset_link_manager()
    link_mod.set_device_verifier(None)
    link_mod.device_services_ready()
    _no_code_open()
    yield
    _no_code_open()
    link_mod.set_device_verifier(None)
    reset_link_manager()
    Base.metadata.drop_all(engine)


@pytest.fixture
def router(monkeypatch):
    router = MemoryRouter()
    hub = RelayHub(get_public_key_hex()[:16], router.transport())
    hub.start()
    monkeypatch.setattr(relay_mod, '_hub', hub)
    return router


@pytest.fixture
def client():
    app = Flask(__name__)
    app.register_blueprint(channel_user_bp)
    return app.test_client()


def _type(client, code=CODE, user=ACCOUNT, addr='127.0.0.1', token=None, **body):
    token = token or generate_jwt(user, 'owner')
    return client.post(URL, json={'code': code, 'device': True, **body},
                       headers={'Authorization': f'Bearer {token}'},
                       environ_overrides={'REMOTE_ADDR': addr})


def _claiming(phone, code=CODE, account=None, desktop=None):
    """The phone's device token while its code is open: one more signed claim."""
    _, key = pairing.phone_code_keys(code, account or phone.user_id)
    payload = {
        'user_id': phone.user_id, 'username': phone.username,
        'jti': str(uuid.uuid4()), 'iat': int(time.time()),
        'exp': int(time.time()) + 900, 'type': 'access', 'scope': 'hive',
        'node_id': phone.public_hex[:16], 'iss': 'hive:hevolve',
        'node_public_key': phone.public_hex,
        'pair': pairing.phone_code_proof(key, 'phone', phone.public_hex, phone.user_id,
                                         desktop or get_public_key_hex()),
    }
    payload['node_sig'] = phone.key.sign(
        canonical_payload(payload, exclude=('signature',))).hex()
    return pyjwt.encode(payload, 'phone-secret', algorithm='HS256')


def _verify(token):
    from hartos.hartos_bootstrap import _install_device_verifier
    _install_device_verifier()
    return link_mod._DEVICE_VERIFIER(token, 'relay:abc')


def _grant(phone):
    with db_session() as db:
        row = ConsentService.active_grant(db, ACCOUNT, 'device_access',
                                          scope=device_scope(phone.public_hex))
        return row and (row.paired_user_id, row.label)


def _asked(phone):
    """An Allow card was filed for this phone (a row never granted)."""
    with db_session() as db:
        row = ConsentService.ask_on_file(
            db, ACCOUNT, 'device_access', scope=device_scope(phone.public_hex))
        return row is not None and row.granted_at is None


def _offers(router):
    inbox = relay_topic(pairing.phone_code_keys(CODE, ACCOUNT)[0])
    return [env for topic, env in list(router.published) if topic == inbox]


def test_the_values_both_ends_derive():
    """Computed once with another scrypt (cryptography's); the phone's Kotlin
    test holds the same numbers."""
    inbox, key = pairing.phone_code_keys(' abcd-2345 ', ACCOUNT)
    assert inbox == '785223ebbdfa90649c743832aec66e18'
    assert pairing.phone_code_proof(key, 'desktop', '0f' * 8, '0f' * 32, 'cd' * 32) == (
        '5669e6ce301fb9b7b3d8f5b0983b0f53110b1322d2989172a0e3035b75cda824')
    assert pairing.phone_code_proof(key, 'phone', 'ab' * 32, ACCOUNT, '0f' * 32) == (
        '373a6cf59311e06bca7c2cad7e351e20007aaf3651aeb4efb4cbe94befc8d7c8')


def test_typing_the_code_offers_this_desktop_to_that_phone(client, router):
    reply = _type(client)
    assert reply.status_code == 200, reply.get_json()
    offer = _offers(router)[0]['pair']
    _, key = pairing.phone_code_keys(CODE, ACCOUNT)
    assert (offer['inbox'], offer['ed25519'], offer['x25519']) == (
        get_public_key_hex()[:16], get_public_key_hex(), get_x25519_public_hex())
    assert offer['mac'] == pairing.phone_code_proof(
        key, 'desktop', offer['inbox'], offer['ed25519'], offer['x25519'])


def test_the_phone_that_showed_the_code_is_linked_with_no_card(client, router):
    phone = Phone(user_id=ACCOUNT, username='Pixel')
    _type(client)
    from hartos.hartos_bootstrap import _install_device_verifier
    _install_device_verifier()
    assert _accept(_hello(phone, token=_claiming(phone))) is not None
    assert _grant(phone) == (ACCOUNT, 'Pixel')
    assert not _asked(phone)


def test_the_offer_repeats_until_the_phone_is_in(client, router, monkeypatch):
    # A phone that starts listening late still gets one; once it is in, no more.
    monkeypatch.setattr(api_channels, '_OFFER_EVERY_SECONDS', 0.05)
    monkeypatch.setattr(api_channels, '_OFFER_TIMES', 2000)   # 100 s: only the phone ends it
    _type(client)
    deadline = time.monotonic() + 5
    while len(_offers(router)) < 3 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(_offers(router)) >= 3
    assert _verify(_claiming(Phone(user_id=ACCOUNT)))['status'] == 'ok'
    for thread in threading.enumerate():
        if thread.name == 'phone-pair-offer':
            thread.join(5)
            assert not thread.is_alive()


def test_a_second_code_replaces_the_first(client, router):
    _type(client)
    _type(client, code='WXYZ6789')
    assert _verify(_claiming(Phone(user_id=ACCOUNT)))['status'] == 'pending'
    assert _verify(_claiming(Phone(user_id=ACCOUNT), code='WXYZ6789'))['status'] == 'ok'


def test_a_phone_already_allowed_answers_a_new_code_too(client, router, monkeypatch):
    """Back from another desktop: the box that took the code waits for
    consent.granted, and said no phone answered while the phone was in."""
    from integrations.social import consent_service
    phone = Phone(user_id=ACCOUNT)
    _type(client)
    assert _verify(_claiming(phone))['status'] == 'ok'
    said = []
    monkeypatch.setattr(consent_service, '_emit', lambda topic, data, **kw: said.append((topic, data)))
    assert _verify(_claiming(phone))['status'] == 'ok'
    assert said == [], 'no code is open: a plain re-dial tells nobody'
    _type(client)
    assert _verify(_claiming(phone))['status'] == 'ok'
    assert [(t, d['scope']) for t, d in said] == [
        ('consent.granted', device_scope(phone.public_hex))]
    assert _verify(_claiming(Phone(user_id=ACCOUNT)))['status'] == 'pending', 'the code is used up'
    with db_session(commit=True) as db:
        ConsentService.revoke_consent(db, ACCOUNT, 'device_access',
                                      scope=device_scope(phone.public_hex))
    assert _verify(_claiming(phone))['status'] == 'denied', 'one Block still ends it'


def test_a_code_admits_one_phone_once(client, router):
    first, second = Phone(user_id=ACCOUNT), Phone(user_id=ACCOUNT)
    _type(client)
    assert _verify(_claiming(first))['status'] == 'ok'
    assert _verify(_claiming(second))['status'] == 'pending'
    assert _asked(second) and _grant(second) is None


@pytest.mark.parametrize('claim', [
    {'code': 'WXYZ6789'}, {'desktop': 'ab' * 32}])
def test_a_claim_for_another_code_or_desktop_only_asks(client, router, claim):
    phone = Phone(user_id=ACCOUNT)
    _type(client)
    assert _verify(_claiming(phone, **claim))['status'] == 'pending'
    assert _asked(phone) and _grant(phone) is None


def test_a_phone_signed_in_as_someone_else_only_asks(client, router):
    phone = Phone(user_id='77')
    _type(client)
    assert _verify(_claiming(phone, account=ACCOUNT))['status'] == 'pending'
    assert _grant(phone) is None


def test_an_expired_code_only_asks(client, router, monkeypatch):
    phone = Phone(user_id=ACCOUNT)
    _type(client)
    later = time.monotonic() + 16 * 60
    monkeypatch.setattr(pairing.time, 'monotonic', lambda: later)
    assert _verify(_claiming(phone))['status'] == 'pending'


def test_a_blocked_phone_comes_back_only_by_a_new_code(client, router):
    phone = Phone(user_id=ACCOUNT)
    with db_session(commit=True) as db:
        ConsentService.grant_consent(db, ACCOUNT, 'device_access',
                                     scope=device_scope(phone.public_hex),
                                     paired_user_id=ACCOUNT)
        ConsentService.revoke_consent(db, ACCOUNT, 'device_access',
                                      scope=device_scope(phone.public_hex))
    assert _verify(_claiming(phone))['status'] == 'denied'
    _type(client)
    assert _verify(_claiming(phone))['status'] == 'ok'


def test_only_the_owner_at_this_desktop_may_type_it(client, router, monkeypatch):
    assert _type(client, addr='192.168.0.50').status_code == 403
    assert _type(client, user='77').status_code == 403
    monkeypatch.delenv('HEVOLVE_OWNER_USER_ID')
    assert _type(client).status_code == 403
    assert router.published == []


def test_a_guest_desktop_is_told_to_sign_in(client, router, monkeypatch):
    guest = str(uuid.uuid4())
    with db_session(commit=True) as db:
        db.add(User(id=guest, username='guest', user_type='human'))
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', guest)
    reply = _type(client, user=guest)
    assert reply.status_code == 409
    assert 'Sign in' in reply.get_json()['error']
    assert router.published == []


def test_a_desktop_off_the_relay_says_so(client, monkeypatch):
    monkeypatch.setattr(relay_mod, '_hub', None)
    reply = _type(client)
    assert reply.status_code == 503
    assert 'internet' in reply.get_json()['error']


def test_a_relay_lost_as_the_code_is_typed_says_so_and_holds_no_code(
        client, router, monkeypatch):
    def gone(topic, envelope):
        raise ConnectionError('PeerLink relay is not joined')
    monkeypatch.setattr(relay_mod.get_relay_hub(), 'publish', gone)
    assert _type(client).status_code == 503
    phone = Phone(user_id=ACCOUNT)
    assert _verify(_claiming(phone))['status'] == 'pending'


def test_a_code_of_the_wrong_length_is_refused(client, router):
    assert _type(client, code='ABC').status_code == 400
    assert router.published == []


def test_a_channel_code_still_takes_the_channel_path(client, router, monkeypatch, tmp_path):
    seen = []

    class Channels:
        def verify_pairing(self, channel, sender, code):
            seen.append((channel, code))

    monkeypatch.setattr(pairing, 'PairingManager', Channels)
    reply = client.post(URL, json={'code': 'QQQQQQ-1111', 'channel': 'telegram'},
                        headers={'Authorization': f"Bearer {generate_jwt(ACCOUNT, 'owner')}"})
    assert reply.status_code == 400 and seen == [('telegram', 'QQQQQQ-1111')]
    assert router.published == []


def test_the_code_is_in_no_log_line_and_no_frame(client, router, caplog):
    caplog.set_level(logging.DEBUG)
    phone = Phone(user_id=ACCOUNT)
    _type(client)
    _verify(_claiming(phone))
    assert CODE not in caplog.text
    assert CODE not in str(router.published)
