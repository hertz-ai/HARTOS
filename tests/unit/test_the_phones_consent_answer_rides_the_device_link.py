"""The phone reaches its own desktop's consent door over the device link.

Owner, 22 Nov 2026: the phone may send a password over the internet, "only
to the node that asked", and never store-and-forward through central.

A desktop files a credential ask; the phone's overlay answers with POST
https://azurekong.hertzai.com/api/social/consent (and /consent/decline), the
call it already makes.  Until now no row in the mobile adapter covered those
calls, so the desktop answered ``not_here`` and the only place the phone
could send a typed password was the cloud, which does not hold the desktop's
ask.  Now three rows map the answer, the no, and the read of one ask (GET
/api/social/consent?request_id=) to the desktop's own consent route, and the
handshake names them.

Real: the handshake, the receive loop, the API gate (security.middleware),
the adapter, the consent blueprint and its auth (social.auth.require_auth),
the vault (in memory).  Fake values only; nothing leaves the process.
"""
import os
import sys
import types

os.environ['HEVOLVE_DB_PATH'] = ':memory:'

import pytest  # noqa: E402
from flask import Flask  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from core.peer_link.link import PeerLink  # noqa: E402
from integrations.mobile_adapter import adapter, aliases  # noqa: E402
from integrations.social.models import Base, UserConsent, db_session, get_engine  # noqa: E402
from security.middleware import _apply_api_auth  # noqa: E402
from tests.unit.module_swap import swap_modules  # noqa: E402
from tests.unit.test_mobile_adapter import (  # noqa: E402
    PHONE_USER, _api, _ask, _body)
from tests.unit.test_peer_link_device_links import (  # noqa: E402,F401
    _accept, _desktop, _hello, _install_real_verifier, phone)

CLOUD = aliases.CLOUD
CONSENT = f'https://{CLOUD}/api/social/consent'
SECRET = 'fake-Tr0ub4dor&3-horse'
ASK = '{"key_name": "site_password", "label": "Site password", ' \
      '"used_by": "the login step", "description": "Needed to sign in."}'
NAME = 'SITE_PASSWORD'
SCOPE = 'secret:' + NAME
NODE = 'bbbb9d3e55f0a7c2'
ROWS = [f'POST {CLOUD} /api/social/consent 15',
        f'POST {CLOUD} /api/social/consent/decline 15',
        f'GET {CLOUD} /api/social/consent 15']


@pytest.fixture
def desktop(monkeypatch, _desktop):  # noqa: F811
    """A desktop whose owner is the phone's user: the consent blueprint
    behind the real API gate, the adapter installed, an ask on file."""
    from hartos import ai_key_vault
    from integrations.social import consent_api, consent_service
    from security import key_delegation, node_integrity
    from security.secrets_manager import SecretsManager
    monkeypatch.setenv('NUNBA_BUNDLED', '1')
    monkeypatch.setenv('HEVOLVE_NODE_TIER', 'flat')
    monkeypatch.setenv('HEVOLVE_OWNER_USER_ID', PHONE_USER)
    for name in ('HEVOLVE_API_KEY', 'TRUSTED_PROXY', 'NUNBA_CI',
                 'HEVOLVE_MASTER_KEY', NAME):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(node_integrity, 'get_public_key_hex',
                        lambda: NODE + 'cd' * 24)
    monkeypatch.setattr(key_delegation, 'get_node_tier', lambda: 'flat')
    Base.metadata.create_all(get_engine())
    SecretsManager.reset()
    ai_key_vault.AIKeyVault.reset()
    monkeypatch.setattr(ai_key_vault, '_instance', None)
    emitted = []
    monkeypatch.setattr(consent_service, '_emit',
                        lambda topic, data, msg_id=None:
                        emitted.append((topic, dict(data), msg_id)))
    ai_key_vault.request_credential(ASK, agent_id='42')
    [(_, _, msg_id)] = [e for e in emitted if e[0] == 'consent.request']
    app = Flask('nunba')
    app.register_blueprint(consent_api.consent_bp)
    _apply_api_auth(app)
    yield types.SimpleNamespace(app=app, ask=msg_id.split(':', 1)[1])
    adapter.set_host_app(None)
    ai_key_vault.AIKeyVault.reset()
    SecretsManager.reset()
    os.environ.pop(NAME, None)


def _no_api_key():
    """The real secrets module with no API key set for the gate to read (the
    other device-link files swap in a stub with get_secret only; the vault
    under test here needs the rest of the module)."""
    import security.secrets_manager as real
    fake = types.SimpleNamespace(**{k: v for k, v in vars(real).items()
                                    if not k.startswith('__')})
    fake.get_secret = lambda name: ''
    return fake


def _installed(desktop):
    return swap_modules({'security.secrets_manager': _no_api_key()})


def _owners_link(phone):
    """The device link of a phone this node's owner allowed.  The borrowed
    ``_device_link`` allows the phone for the other file's owner; the node
    here has its own.  Allowed as the account its token names (#306)."""
    from tests.unit.test_device_access_gate import pair
    pair(phone, os.environ['HEVOLVE_OWNER_USER_ID'])
    _install_real_verifier()
    return _accept(_hello(phone, phone.token()))


def _open(rid):
    from integrations.social.consent_service import open_ask
    with db_session() as db:
        return db.query(UserConsent).filter(
            UserConsent.id == rid, open_ask()).count() == 1


def _value():
    from hartos.ai_key_vault import get_ai_key_vault
    return get_ai_key_vault().get_tool_key(NAME) or ''


@pytest.fixture
def owner_account():
    """The owner's users row: the door takes the owner's allowed phone as
    this account (H4).  Removed after, so no other test sees it."""
    from integrations.social.models import User
    with db_session() as db:
        added = not db.query(User).filter_by(id=PHONE_USER).first()
        if added:
            db.add(User(id=PHONE_USER, username='owner-285', display_name='Owner',
                        user_type='human'))
    yield PHONE_USER
    if added:
        with db_session() as db:
            db.query(User).filter_by(id=PHONE_USER).delete()


def test_the_three_consent_calls_resolve_to_the_desktops_own_route():
    assert aliases.resolve('POST', CONSENT) == '/api/social/consent'
    assert aliases.resolve('POST', CONSENT + '/decline') == '/api/social/consent/decline'
    assert aliases.resolve('GET', CONSENT + '?request_id=row-1') == \
        '/api/social/consent?request_id=row-1'
    # and nothing beside them
    for method, url in (('POST', CONSENT + '/revoke'), ('POST', CONSENT + '/reopen'),
                        ('DELETE', CONSENT), ('PUT', CONSENT),
                        ('GET', CONSENT + '/decline'),
                        ('POST', 'https://elsewhere.example/api/social/consent')):
        assert aliases.resolve(method, url) is None, (method, url)


def test_the_handshake_names_the_consent_rows(desktop, monkeypatch):
    # HARTOS's own app is this one (no /prompts): the agent-list row, which
    # b49be9ffd judges on HARTOS's app and keeps while none is loaded, is not
    # claimed here.
    monkeypatch.setitem(sys.modules, 'hart_intelligence',
                        types.SimpleNamespace(app=desktop.app))
    with _installed(desktop):
        assert adapter.install(desktop.app)
        paths = PeerLink._get_local_capabilities()['mobile_paths']
    assert paths == ROWS, 'only the routes this app serves, the consent three'
    assert [r for r in aliases.served() if '/api/social/consent' in r] == ROWS


def test_the_rows_that_were_there_are_still_there():
    served = aliases.served()
    for row in (f'POST {CLOUD} /chat/teachme2 1200', f'POST {CLOUD} /chat/custom_gpt 1200',
                f'POST {CLOUD} /api/agent/approval 15', f'POST {CLOUD} /api/vision/frame 5',
                # 6a1f8c006: PersonAsk.read, the ask a tapped Firebase banner names
                f'GET {CLOUD} /api/agent/approval 15',
                # a7f85e29e: an agent's photo; 07a6d6307: the agent list (on
                # HARTOS's own app since b49be9ffd) and its portraits
                f'POST {CLOUD} /makeit/upload_image/ 15',
                f'GET {aliases.MAILER} /getprompt_userid/ 15',
                f'GET {CLOUD} /uploads/ 15',
                # 70883ca02 (#169): the create screens' voice step and the Persona list
                f'POST {CLOUD} /makeit/upload_audio/ 15',
                f'GET {CLOUD} /db/get_all_images/ 15',
                # #282 (13 Dec): a reply's spoken sentence, for a phone off the home network
                f'GET {CLOUD} /tts/audio/ 15'):
        assert row in served
    assert len(served) == 14   # the eleven above and the three consent ROWS


def test_a_desktop_without_the_consent_route_claims_none_of_them():
    app = Flask('bare')
    assert [r for r in aliases.on_host(app) if 'consent' in r.path] == []


def test_the_phones_answer_reaches_the_real_consent_door(
        desktop, phone, owner_account, monkeypatch):  # noqa: F811
    """The device link carries the call into the desktop's own route, through
    the gate, as a remote caller.  The door's own sign-in rule then decides:
    the phone's device token is no account token, and the call names the ask
    it answers, so the door takes the owner's allowed phone as the owner
    (design step H4).  Live 13 Dec 18:03:45 (#285): the owner's OK from the
    S23 off Wi-Fi was refused 401 unknown_token here.  ``not_here`` would
    have sent the password to the cloud; this never does."""
    from integrations.social import auth
    asked = []
    real = auth._get_user_from_token
    monkeypatch.setattr(auth, '_get_user_from_token',
                        lambda token: asked.append(token) or real(token))
    with _installed(desktop):
        assert adapter.install(desktop.app)
        link = _owners_link(phone)
        token = phone.token()
        replies = _ask(link, _api(phone, CONSENT, token=token, body={
            'consent_type': 'credential', 'request_id': desktop.ask,
            'scope': SCOPE, 'node_id': NODE, 'user_id': PHONE_USER,
            'value': SECRET}))
    assert len(replies) == 1
    reply = replies[0]
    assert reply['type'] == 'api_reply', 'claimed: never not_here'
    assert asked == [token], "the consent route's own sign-in was asked first"
    assert reply.get('status') == 201, reply
    assert SECRET not in str(_body(reply))
    assert _value() == SECRET and not _open(desktop.ask)


def test_the_owners_phone_reads_and_declines_its_ask_by_request_id(
        desktop, phone, owner_account):  # noqa: F811
    """The phone's own token, nothing stood in: the read of one ask and the
    no for it."""
    with _installed(desktop):
        assert adapter.install(desktop.app)
        link = _owners_link(phone)
        read = _ask(link, _api(phone, CONSENT + '?request_id=' + desktop.ask,
                               method='GET'))[0]
        no = _ask(link, _api(phone, CONSENT + '/decline', body={
            'consent_type': 'credential', 'request_id': desktop.ask,
            'user_id': PHONE_USER}), rid='a-2')[0]
    assert read.get('status') == 200, read
    [row] = _body(read)['data']['consents']
    assert (row['id'], row['scope'], row['node_id']) == (desktop.ask, SCOPE, NODE)
    assert no.get('status') == 200, no
    assert _body(no)['data'] == {'declined': True, 'id': desktop.ask}
    assert not _open(desktop.ask) and _value() == ''


def test_the_owners_phone_names_no_ask_and_is_refused(
        desktop, phone, owner_account):  # noqa: F811
    """H4 stays narrow: the phone answers or reads one ask by its request_id;
    it can never grant a consent nobody asked for, nor list the owner's."""
    with _installed(desktop):
        assert adapter.install(desktop.app)
        link = _owners_link(phone)
        grant = _ask(link, _api(phone, CONSENT, body={
            'consent_type': 'credential', 'scope': SCOPE, 'node_id': NODE,
            'user_id': PHONE_USER, 'value': SECRET}))[0]
        listed = _ask(link, _api(phone, CONSENT, method='GET'), rid='a-2')[0]
    assert grant.get('status') == 401, grant
    assert listed.get('status') == 401, listed
    assert _value() == '' and _open(desktop.ask)


def test_the_owners_phone_admits_no_new_phone(desktop, phone, owner_account):  # noqa: F811
    """rv_5c80 C-1: a second phone's device_access ask.  The owner's phone
    shows only the push's words, which state the newcomer's own name as fact
    and carry no fingerprint, so its yes is refused and lets nobody in (owner
    14 Dec: a phone admits a phone only with that phone's pairing code, not
    built yet).  Its no still closes the ask."""
    import jwt as pyjwt
    from integrations.social.auth import file_device_access_ask, verify_device_jwt
    from tests.unit.test_device_access_gate import Phone
    owner = os.environ['HEVOLVE_OWNER_USER_ID']
    newcomer = Phone(user_id='55555', username='Owner S23')
    with db_session() as db:
        file_device_access_ask(db, owner, newcomer.public_hex, pyjwt.decode(
            newcomer.token(), options={'verify_signature': False}))
    with db_session() as db:
        rid = db.query(UserConsent).filter(
            UserConsent.user_id == owner,
            UserConsent.consent_type == 'device_access',
            UserConsent.paired_user_id == '55555').first().id
    with _installed(desktop):
        assert adapter.install(desktop.app)
        link = _owners_link(phone)
        yes = _ask(link, _api(phone, CONSENT, body={
            'request_id': rid, 'user_id': PHONE_USER}))[0]
        with db_session() as db:
            after_yes = verify_device_jwt(db, newcomer.token(), owner)['status']
        open_after_yes = _open(rid)
        no = _ask(link, _api(phone, CONSENT + '/decline', body={
            'request_id': rid, 'user_id': PHONE_USER}), rid='a-2')[0]
    assert yes.get('status') == 403, yes
    assert after_yes == 'pending' and open_after_yes, 'the yes admitted nobody'
    assert no.get('status') == 200, no
    assert not _open(rid)


def test_the_owners_phone_opens_no_other_consent_door(
        desktop, phone, owner_account, monkeypatch):  # noqa: F811
    """Revoke, later and reopen are no device-link rows and take no phone,
    even one naming the ask: the door's own sign-in refuses it."""
    from integrations.social import auth
    asked = []
    real = auth._get_user_from_token
    monkeypatch.setattr(auth, '_get_user_from_token',
                        lambda token: asked.append(token) or real(token))
    with _installed(desktop):
        _owners_link(phone)
        client = desktop.app.test_client()
        for path in ('/api/social/consent/revoke', '/api/social/consent/later',
                     '/api/social/consent/reopen'):
            r = client.post(path, json={'request_id': desktop.ask, 'consent_id': desktop.ask,
                                        'consent_type': 'credential', 'scope': SCOPE},
                            headers={'Authorization': 'Bearer ' + phone.token()})
            assert r.status_code == 401, (path, r.status_code, r.get_data(as_text=True))
    assert len(asked) == 3, 'each door ran its own sign-in'
    assert _open(desktop.ask)


def test_a_phone_allowed_as_another_account_answers_none_of_the_owners_asks(
        desktop, phone, owner_account):  # noqa: F811
    """Allowed, but as account 10077: it speaks for nobody here (review of
    ec468c821, C2)."""
    from tests.unit.test_device_access_gate import Phone, pair
    other = Phone(user_id='10077', username='Someone else')
    with _installed(desktop):
        assert adapter.install(desktop.app)
        _owners_link(phone)
        pair(other, PHONE_USER)  # the owner allows it, signed in as 10077
        link = _accept(_hello(other, other.token()))
        reply = _ask(link, _api(other, CONSENT, body={
            'consent_type': 'credential', 'request_id': desktop.ask,
            'scope': SCOPE, 'node_id': NODE, 'user_id': '10077',
            'value': SECRET}))[0]
    assert reply.get('status') == 401, reply
    assert _value() == '' and _open(desktop.ask)


def test_with_no_users_row_for_the_owner_the_phone_is_refused(desktop, phone):  # noqa: F811
    """The owner's phone stands for the owner's account; with no such
    account on this desktop it stands for nobody."""
    with _installed(desktop):
        assert adapter.install(desktop.app)
        link = _owners_link(phone)
        reply = _ask(link, _api(phone, CONSENT, body={
            'consent_type': 'credential', 'request_id': desktop.ask,
            'scope': SCOPE, 'node_id': NODE, 'user_id': PHONE_USER,
            'value': SECRET}))[0]
    assert reply.get('status') == 401, reply
    assert _value() == '' and _open(desktop.ask)


def test_with_the_owner_known_the_answer_over_the_link_is_stored_on_the_desktop(
        desktop, phone, monkeypatch):  # noqa: F811
    """The same call with an account token for the owner (stood in for
    here; the phone's own token is test_the_phones_answer_reaches_the_real_
    consent_door): the real route binds the answer to its ask and this node, stores the value
    in this desktop's vault, and closes the ask."""
    from integrations.social import auth
    from integrations.social.models import get_db
    monkeypatch.setattr(auth, '_get_user_from_token', lambda token: (
        types.SimpleNamespace(id=PHONE_USER, is_admin=False, is_moderator=False),
        get_db()))
    with _installed(desktop):
        assert adapter.install(desktop.app)
        link = _owners_link(phone)
        read = _ask(link, _api(phone, CONSENT + '?request_id=' + desktop.ask,
                               method='GET'))[0]
        assert read.get('status') == 200
        [row] = _body(read)['data']['consents']
        assert (row['id'], row['scope'], row['node_id']) == (desktop.ask, SCOPE, NODE)
        wrong = _ask(link, _api(phone, CONSENT, body={
            'request_id': desktop.ask, 'scope': row['scope'],
            'node_id': 'aaaa1c0277deb4e1', 'user_id': PHONE_USER,
            'value': SECRET}), rid='a-2')[0]
        assert wrong.get('status') == 404 and _value() == ''
        reply = _ask(link, _api(phone, CONSENT, body={
            'consent_type': 'credential', 'request_id': desktop.ask,
            'scope': row['scope'], 'node_id': row['node_id'],
            'user_id': PHONE_USER, 'value': SECRET}), rid='a-3')[0]
    assert reply.get('status') == 201, reply
    assert SECRET not in str(_body(reply))
    assert _value() == SECRET and not _open(desktop.ask)


def test_a_no_over_the_link_runs_the_real_decline_route(desktop, phone, monkeypatch):  # noqa: F811
    from integrations.social import auth
    from integrations.social.models import get_db
    monkeypatch.setattr(auth, '_get_user_from_token', lambda token: (
        types.SimpleNamespace(id=PHONE_USER, is_admin=False, is_moderator=False),
        get_db()))
    with _installed(desktop):
        assert adapter.install(desktop.app)
        link = _owners_link(phone)
        reply = _ask(link, _api(phone, CONSENT + '/decline', body={
            'consent_type': 'credential', 'request_id': desktop.ask,
            'user_id': PHONE_USER}))[0]
    assert reply.get('status') == 200
    assert _body(reply)['data'] == {'declined': True, 'id': desktop.ask}
    assert not _open(desktop.ask) and _value() == ''


def test_an_answer_under_another_users_token_never_reaches_the_door(
        desktop, phone, monkeypatch):  # noqa: F811
    """/api/social/ is outside the API gate, so on this road the adapter's
    own rule is the first hold: a call whose token names another user than
    the link's is refused there, and the consent route is never run."""
    from integrations.social import auth
    from tests.unit.test_device_access_gate import Phone
    asked = []
    monkeypatch.setattr(auth, '_get_user_from_token',
                        lambda token: asked.append(token) or (None, None))
    other = Phone(user_id='10077', username='Someone else')
    with _installed(desktop):
        assert adapter.install(desktop.app)
        link = _owners_link(phone)
        reply = _ask(link, _api(phone, CONSENT, token=other.token(), body={
            'consent_type': 'credential', 'request_id': desktop.ask,
            'scope': SCOPE, 'node_id': NODE, 'user_id': '10077',
            'value': SECRET}))[0]
    assert reply.get('status') == 403, reply
    assert asked == [], 'the route was never run'
    assert SECRET not in str(_body(reply))
    assert _value() == '' and _open(desktop.ask)


def test_the_typed_value_is_in_no_log_line_on_the_device_link_path(
        desktop, phone, monkeypatch, caplog):  # noqa: F811
    import logging
    from integrations.social import auth
    from integrations.social.models import get_db
    monkeypatch.setattr(auth, '_get_user_from_token', lambda token: (
        types.SimpleNamespace(id=PHONE_USER, is_admin=False, is_moderator=False),
        get_db()))
    with caplog.at_level(logging.DEBUG), _installed(desktop):
        assert adapter.install(desktop.app)
        link = _owners_link(phone)
        for node in ('aaaa1c0277deb4e1', NODE):
            _ask(link, _api(phone, CONSENT, body={
                'request_id': desktop.ask, 'scope': SCOPE, 'node_id': node,
                'user_id': PHONE_USER, 'value': SECRET}), rid='a-' + node[:4])
    assert _value() == SECRET
    assert SECRET not in caplog.text
    assert caplog.records, 'the path did log (shape only)'
